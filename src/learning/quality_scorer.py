```python
"""Per-task quality scoring for the agent runner.

Runs after every successful task, computes a 0-100 quality score from four
weighted components, appends the result (plus structured signals) to
logs/tasks.jsonl, and exposes a `--quality-report` CLI flag that prints the
bottom 20 near-misses grouped by task type.

Score components
----------------
a) efficiency   - retries / tool-calls used vs. median for that task type
b) cost         - tokens / latency vs. p50 for that task type
c) validation   - output validation checks passed
d) correction   - user correction or re-run detected within 10 minutes

A task that technically succeeded but scores below NEAR_MISS_THRESHOLD is
flagged `near_miss: true`.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, Iterable, List, Optional, Sequence

LOG_PATH = os.environ.get("TASK_LOG_PATH", "logs/tasks.jsonl")
CORRECTION_WINDOW_SECONDS = 10 * 60
NEAR_MISS_THRESHOLD = 70
NEAR_MISS_REPORT_LIMIT = 20

WEIGHTS = {
    "efficiency": 0.25,
    "cost": 0.25,
    "validation": 0.30,
    "correction": 0.20,
}


@dataclass
class TaskMetrics:
    """Raw signals collected for a single task execution."""

    task_id: str
    task_type: str
    started_at: float
    finished_at: float
    retries: int = 0
    tool_calls: int = 0
    tokens: int = 0
    latency_ms: int = 0
    validation_checks_total: int = 0
    validation_checks_passed: int = 0
    corrected: bool = False
    rerun: bool = False
    success: bool = True
    error: Optional[str] = None


@dataclass
class QualityResult:
    task_id: str
    task_type: str
    score: float
    near_miss: bool
    components: Dict[str, float]
    signals: Dict[str, Any] = field(default_factory=dict)


def _ratio_score(actual: float, baseline: float, cap: float = 2.0) -> float:
    """Map actual/baseline into 0-100 where baseline == 100 and 2x baseline == 0."""
    if baseline <= 0:
        return 100.0
    ratio = actual / baseline
    if ratio <= 1.0:
        return 100.0
    return max(0.0, 100.0 * (1.0 - (min(ratio, cap) - 1.0) / (cap - 1.0)))


class TaskQualityScorer:
    """Scores successful tasks and persists results to a JSONL log."""

    def __init__(
        self,
        log_path: str = LOG_PATH,
        baseline_path: Optional[str] = None,
        threshold: int = NEAR_MISS_THRESHOLD,
    ) -> None:
        self.log_path = log_path
        self.threshold = threshold
        self.baselines: Dict[str, Dict[str, float]] = {}
        if baseline_path:
            self.load_baselines(baseline_path)

    # -- baselines ---------------------------------------------------------

    def load_baselines(self, path: str) -> None:
        with open(path, "r", encoding="utf-8") as fh:
            self.baselines = json.load(fh)

    def _median_retries(self, task_type: str, samples: Sequence[TaskMetrics]) -> float:
        stored = self.baselines.get(task_type, {}).get("median_retries")
        if stored is not None:
            return float(stored)
        return statistics.median([s.retries for s in samples]) if samples else 0.0

    def _median_tool_calls(self, task_type: str, samples: Sequence[TaskMetrics]) -> float:
        stored = self.baselines.get(task_type, {}).get("median_tool_calls")
        if stored is not None:
            return float(stored)
        return statistics.median([s.tool_calls for s in samples]) if samples else 0.0

    def _p50_tokens(self, task_type: str, samples: Sequence[TaskMetrics]) -> float:
        stored = self.baselines.get(task_type, {}).get("p50_tokens")
        if stored is not None:
            return float(stored)
        return statistics.median([s.tokens for s in samples]) if samples else 0.0

    def _p50_latency(self, task_type: str, samples: Sequence[TaskMetrics]) -> float:
        stored = self.baselines.get(task_type, {}).get("p50_latency_ms")
        if stored is not None:
            return float(stored)
        return statistics.median([s.latency_ms for s in samples]) if samples else 0.0

    # -- scoring ------------------------------------------------------------

    def score(
        self,
        metrics: TaskMetrics,
        history: Iterable[TaskMetrics] = (),
    ) -> QualityResult:
        history = list(history)
        same_type = [m for m in history if m.task_type == metrics.task_type]

        baseline_retries = self._median_retries(metrics.task_type, same_type)
        baseline_tools = self._median_tool_calls(metrics.task_type, same_type)
        baseline_tokens = self._p50_tokens(metrics.task_type, same_type)
        baseline_latency = self._p50_latency(metrics.task_type, same_type)

        # (a) retries / tool-calls vs. median for task type
        effort = _ratio_score(
            metrics.retries + metrics.tool_calls,
            baseline_retries + baseline_tools,
        )

        # (b) tokens / latency vs. p50
        token_score = _ratio_score(metrics.tokens, baseline_tokens)
        latency_score = _ratio_score(metrics.latency_ms, baseline_latency)
        cost = 0.5 * token_score + 0.5 * latency_score

        # (c) output validation checks passed
        if metrics.validation_checks_total <= 0:
            validation = 50.0  # no checks configured: neutral
        else:
            validation = 100.0 * (
                metrics.validation_checks_passed / metrics.validation_checks_total
            )

        # (d) user correction or re-run within the correction window
        corrected = metrics.corrected or metrics.rerun
        correction = 0.0 if corrected else 100.0

        components = {
            "efficiency": round(efficiency := effort, 2),
            "cost": round(cost, 2),
            "validation": round(validation, 2),
            "correction": round(correction, 2),
        }

        score = round(
            WEIGHTS["efficiency"] * efficiency
            + WEIGHTS["cost"] * cost
            + WEIGHTS["validation"] * validation
            + WEIGHTS["correction"] * correction,
            2,
        )

        signals = {
            "retries": metrics.retries,
            "tool_calls": metrics.tool_calls,
            "median_retries": baseline_retries,
            "median_tool_calls": baseline_tools,
            "tokens": metrics.tokens,
            "p50_tokens": baseline_tokens,
            "latency_ms": metrics.latency_ms,
            "p50_latency_ms": baseline_latency,
            "validation_checks_passed": metrics.validation_checks_passed,
            "validation_checks_total": metrics.validation_checks_total,
            "corrected": corrected,
            "correction_window_seconds": CORRECTION_WINDOW_SECONDS,
            "duration_seconds": round(metrics.finished_at - metrics.started_at, 3),
        }

        return QualityResult(
            task_id=metrics.task_id,
            task_type=metrics.task_type,
            score=score,
            near_miss=score < self.threshold,
            components=components,
            signals=signals,
        )

    # -- persistence --------------------------------------------------------

    def record(self, result: QualityResult, success: bool = True) -> Dict[str, Any]:
        entry = {
            "ts": time.time(),
            "task_id": result.task_id,
            "task_type": result.task_type,
            "success": success,
            "score": result.score,
           