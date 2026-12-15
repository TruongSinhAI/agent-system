```python
"""quality.py — post-task quality scoring, persistence, stats, and regression alerts.

Runs after every task completes and emits a 0-100 score composed of four
weighted components:

  (a) completeness   — output coverage of the task's acceptance criteria
  (b) tool_efficiency— minimum_expected_steps / actual_steps
  (c) cost_efficiency— per-task-type token/cost baseline vs. actual
  (d) self_consistency— cheap LLM judge rubric score

Scores are appended to ``metrics/quality.jsonl``. The existing ``stats``
command exposes ``quality p50/p90``. A regression alert fires when the
7-day rolling p50 drops more than 10 points versus the prior 7-day window.
"""

from __future__ import annotations

import json
import math
import os
import statistics
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_WEIGHTS: Dict[str, float] = {
    "completeness": 0.40,
    "tool_efficiency": 0.20,
    "cost_efficiency": 0.20,
    "self_consistency": 0.20,
}

#: Baseline resource envelopes per task type, used by component (c).
DEFAULT_COST_BASELINE: Dict[str, Dict[str, float]] = {
    "default": {"tokens": 20_000, "cost_usd": 0.40},
    "code_edit": {"tokens": 30_000, "cost_usd": 0.60},
    "research": {"tokens": 45_000, "cost_usd": 0.90},
    "refactor": {"tokens": 60_000, "cost_usd": 1.20},
    "triage": {"tokens": 8_000, "cost_usd": 0.15},
}

METRICS_DIR = Path(os.environ.get("METRICS_DIR", "metrics"))
QUALITY_PATH = METRICS_DIR / "quality.jsonl"

REGRESSION_WINDOW_DAYS = 7
REGRESSION_DROP_POINTS = 10.0
ALERT_COOLDOWN_SECONDS = 6 * 3600

JUDGE_RUBRIC = """You are a strict quality judge. Rate self-consistency of the
task output with its own claims and internal logic on an integer 0-10 scale.
Deduct for: contradictions, unsupported assertions, dangling references,
partial answers to asked sub-questions, and tone/format drift.
Return JSON: {"score": <0-10>, "reason": "<=200 chars"}."""


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class QualityRecord:
    task_id: str
    task_type: str
    ts: str
    score: float
    components: Dict[str, float]
    weights: Dict[str, float]
    actual_steps: int
    minimum_expected_steps: int
    tokens: int
    cost_usd: float
    baseline_tokens: float
    baseline_cost_usd: float
    criteria_total: int
    criteria_met: int
    judge_reason: str = ""
    schema_version: int = 1

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), sort_keys=True)


@dataclass
class TaskResult:
    """Minimal contract a task runner must supply to the scorer."""

    task_id: str
    task_type: str
    output: str
    acceptance_criteria: Sequence[str] = field(default_factory=list)
    actual_steps: int = 0
    minimum_expected_steps: int = 1
    tokens: int = 0
    cost_usd: float = 0.0


# ---------------------------------------------------------------------------
# Component scorers
# ---------------------------------------------------------------------------


def score_completeness(output: str, criteria: Sequence[str]) -> float:
    """(a) Fraction of acceptance criteria satisfied, 0-100.

    A criterion is satisfied when a keyword/phrase probe derived from it is
    present in the output. Empty criteria sets score 100 (nothing to miss).
    """
    if not criteria:
        return 100.0
    haystack = output.lower()
    met = 0
    for criterion in criteria:
        probe = "".join(ch for ch in criterion.lower() if ch.isalnum() or ch == " ")
        tokens = [t for t in probe.split() if len(t) > 2]
        if not tokens:
            met += 1
            continue
        if any(t in haystack for t in tokens):
            met += 1
    return 100.0 * met / len(criteria)


def score_tool_efficiency(actual_steps: int, minimum_expected_steps: int) -> float:
    """(b) 100 when actual == expected, decaying with the actual/expected ratio."""
    expected = max(1, minimum_expected_steps)
    actual = max(1, actual_steps)
    ratio = actual / expected
    if ratio <= 1.0:
        return 100.0
    return max(0.0, 100.0 * math.exp(-(ratio - 1.0)))


def score_cost_efficiency(
    tokens: int,
    cost_usd: float,
    baseline: Mapping[str, float],
) -> float:
    """(c) 100 at or under baseline, linear decay to 0 at 2x baseline."""
    base_tokens = max(1.0, float(baseline.get("tokens", 20_000)))
    base_cost = max(1e-6, float(baseline.get("cost_usd", 0.40)))
    token_ratio = tokens / base_tokens
    cost_ratio = cost_usd / base_cost
    worst = max(token_ratio, cost_ratio)
    if worst <= 1.0:
        return 100.0
    return max(0.0, 100.0 * (2.0 - worst))


def score_self_consistency(
    output: str,
    judge: Callable[[str, str], Mapping[str, Any]],
    rubric: str = JUDGE_RUBRIC,
) -> tuple[float, str]:
    """(d) Cheap LLM judge rubric, rescaled from 0-10 to 0-100."""
    try:
        verdict = judge(rubric, output)
        raw = float(verdict.get("score", 0))
    except Exception:  # judge unavailable -> neutral, not punitive
        return 50.0, "judge unavailable"
    return max(0.0, min(100.0, raw * 10.0)), str(verdict.get("reason", ""))[:200]


# ---------------------------------------------------------------------------
# Scorer
# ---------------------------------------------------------------------------


class QualityScorer:
    """Scores a finished task, persists the record, and checks for regressions."""

    def __init__(
        self,
        path: Path | str = QUALITY_PATH,
        weights: Mapping[str, float] | None = None,
        cost_baseline: Mapping[str, Mapping[str, float]] | None = None,
        judge: Callable[[str, str], Mapping[str, Any]] | None = None,
        alert: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = Path(path)
        self.weights = dict(weights or DEFAULT_WEIGHTS)
        self.cost_baseline = {k: dict(v) for k, v in (cost_baseline or DEFAULT_COST_BASELINE).items()}
        self.judge = judge or _noop_judge
        self.alert = alert or _default_alert
        self.clock = clock
        self._last_alert_ts: float = -math.inf

    # -- scoring ------------------------------------------------------------

    def score(self, result: TaskResult) -> QualityRecord:
        baseline = self.cost_baseline.get(
            result.task_type, self.cost_baseline["default"]
        )
        criteria = list(result.acceptance_criteria)

        completeness = score_completeness(result.output, criteria)
        tool_eff = score_tool_efficiency(result.actual_steps, result.minimum_expected_steps)
        cost_eff = score_cost_efficiency(result.tokens, result.cost_usd, baseline)
        consistency, reason = score_self_consistency