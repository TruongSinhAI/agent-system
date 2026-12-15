"""OutcomeScorer: post-task quality scoring independent of the pass/fail flag.

The scorer produces a 0-100 quality score from four weighted sub-scores:

    completeness  - were all requested sub-goals addressed?
    verification  - was the produced artifact actually validated?
    efficiency    - steps_used / steps_minimal, tokens vs. task-class median
    retries       - penalty per re-plan or self-correction

Every completed task is scored automatically via the task runner's post-hook
(`register_post_hooks`), and each score is appended to
``data/quality_scores.jsonl``.  Aggregation over a trailing window is available
through :meth:`OutcomeScorer.aggregate`.
"""

from __future__ import annotations

import json
import os
import statistics
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_SCORE_PATH = Path(os.environ.get("QUALITY_SCORE_PATH", "data/quality_scores.jsonl"))

WEIGHTS: Dict[str, float] = {
    "completeness": 0.40,
    "verification": 0.30,
    "efficiency": 0.20,
    "retries": 0.10,
}

# Efficiency tuning knobs.
STEP_RATIO_FLOOR = 1.0        # steps_used / steps_minimal at or below this is perfect
STEP_RATIO_CEILING = 3.0      # at or above this, efficiency contributes nothing
TOKEN_RATIO_CEILING = 2.5     # tokens vs. class median at or above this -> 0 efficiency
MIN_HISTORY_FOR_MEDIAN = 3    # fewer samples than this and token efficiency is neutral

# Retry tuning knobs.
RETRY_PENALTY_PER_EVENT = 0.20   # fraction of the retries sub-score lost per event
RETRY_EVENTS = ("replan", "self_correction", "reflection_retry", "tool_retry")

# Verification signal weights (capped at 1.0 before weighting).
VERIFICATION_SIGNALS: Dict[str, float] = {
    "tests_run": 0.35,
    "tests_passed": 0.20,
    "output_parsed": 0.15,
    "schema_check": 0.20,
    "lint_or_typecheck": 0.10,
}


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #

@dataclass
class SubScores:
    completeness: float = 0.0
    verification: float = 0.0
    efficiency: float = 0.0
    retries: float = 0.0

    def clipped(self) -> "SubScores":
        return SubScores(
            completeness=_clamp01(self.completeness),
            verification=_clamp01(self.verification),
            efficiency=_clamp01(self.efficiency),
            retries=_clamp01(self.retries),
        )


@dataclass
class QualityScore:
    """A single task's quality verdict, 0-100, independent of pass/fail."""

    task_id: str
    score: float
    sub_scores: SubScores
    task_class: str = "default"
    passed: Optional[bool] = None
    timestamp: str = field(default_factory=lambda: _now_iso())
    weights: Dict[str, float] = field(default_factory=lambda: dict(WEIGHTS))
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "QualityScore":
        subs = raw.get("sub_scores") or {}
        if isinstance(subs, Mapping):
            subs = SubScores(**{k: float(subs.get(k, 0.0)) for k in SubScores.__dataclass_fields__})
        return cls(
            task_id=raw["task_id"],
            score=float(raw.get("score", 0.0)),
            sub_scores=subs,
            task_class=raw.get("task_class", "default"),
            passed=raw.get("passed"),
            timestamp=raw.get("timestamp", _now_iso()),
            weights=raw.get("weights") or dict(WEIGHTS),
            details=raw.get("details") or {},
        )


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _parse_ts(value: str) -> Optional[datetime]:
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def _parse_window(window: str) -> timedelta:
    """Parse a window spec like '7d', '24h', '30m', or 'all'."""
    window = (window or "7d").strip().lower()
    if window in {"all", "*"}:
        return timedelta(days=365_000)
    unit, _, magnitude = window[-1], window[:-1], None
    digits = window[:-1]
    if not digits.isdigit():
        raise ValueError(f"unrecognized window: {window!r}")
    magnitude = int(digits)
    return timedelta(**{"d": "days", "h": "hours", "m": "minutes", "w": "weeks"}[unit],
                    **{}) if False else _unit_delta(unit, magnitude)


def _unit_delta(unit: str, magnitude: int) -> timedelta:
    return {"d": timedelta(days=magnitude),
            "h": timedelta(hours=magnitude),
            "m": timedelta(minutes=magnitude),
            "w": timedelta(weeks=magnitude)}[unit]


# --------------------------------------------------------------------------- #
# Scorer
# --------------------------------------------------------------------------- #

class OutcomeScorer:
    """Scores completed task results and persists them to JSONL."""

    def __init__(
        self,
        score_path: Path | str = DEFAULT_SCORE_PATH,
        weights: Optional[Mapping[str, float]] = None,
        rubric_runner: Optional[Callable[[Mapping[str, Any]], Sequence[str]]] = None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.score_path = Path(score_path)
        self.weights = self._normalize_weights(weights or WEIGHTS)
        self.rubric_runner = rubric_runner  # (task_result) -> list of satisfied sub-goals
        self.clock = clock
        self._history: Deque[QualityScore] = deque()
        self._load_history()

    # ---------------------------------------------------------------- public

    def score(self, task_result: Mapping[str, Any]) -> QualityScore:
        """Compute the 0-100 quality score for a completed task result."""
        result = dict(task_result or {})
        task_class = str(result.get("task_class") or "default")

        completeness = self._score_completeness(result)
        verification = self._score_verification(result)
        efficiency = self._score_efficiency(result, task_class)
        retries = self._score_retries(result)

        subs = SubScores(completeness, verification, efficiency, retries).clipped()
        total = round(100.0 * sum(self.weights[k] * getattr(subs, k) for k in self.weights), 2)

        quality = QualityScore(
            task_id=str(result.get("task_id") or result.get("id") or f"anon-{int(time.time() * 1000)}"),
            score=total,
            sub_scores=subs,
            task_class=task_class,
            passed=result.get("passed"),
            timestamp=result.get