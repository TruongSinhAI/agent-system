```python
"""Soft-failure scoring layer for agent task evaluation.

A 100% binary success rate carries almost no information: it cannot distinguish
a clean first-try completion from one that needed four retries, three swallowed
tool errors, or a human rewrite afterwards. This module adds a continuous
quality signal on top of the binary outcome.

Per task we record:
  * retries_used            -- re-invocations of the same logical step
  * tool_error_count        -- non-fatal tool failures (fatal ones still fail the task)
  * latency_ms              -- wall-clock task duration
  * latency_norm            -- latency_ms relative to the p50/p95 of that intent
  * output_length_anomaly   -- length far outside the intent's historical spread
  * human_correction_flag   -- a human edited / re-issued the task result

  quality_score = 1 - (0.3*retry_norm + 0.3*latency_norm
                       + 0.2*error_norm + 0.2*correction)

and a daily ``quality_trend`` series is emitted alongside ``success_rate``.
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Dict, Iterable, List, Mapping, Optional, Sequence

# ---------------------------------------------------------------------------
# Weights
# ---------------------------------------------------------------------------

WEIGHT_RETRY = 0.3
WEIGHT_LATENCY = 0.3
WEIGHT_ERROR = 0.2
WEIGHT_CORRECTION = 0.2

assert abs(WEIGHT_RETRY + WEIGHT_LATENCY + WEIGHT_ERROR + WEIGHT_CORRECTION - 1.0) < 1e-9

# Retry / error counts saturate here: anything at or beyond this is "fully bad".
RETRY_SATURATION = 5
ERROR_SATURATION = 5

# Latency is normalised against the intent's p95, with p50 as the "free" floor.
LATENCY_P50_FRACTION = 1.0
LATENCY_P95_FRACTION = 3.0

# Output length anomaly thresholds (multiplicative, vs. intent median).
LENGTH_LOW_RATIO = 0.25
LENGTH_HIGH_RATIO = 4.0

QUALITY_FLOOR = 0.0
QUALITY_CEIL = 1.0

# A task is "soft-failed" when it succeeded but quality is poor.
SOFT_FAILURE_THRESHOLD = 0.6


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclass
class TaskRecord:
    """Raw inputs for a single task execution."""

    task_id: str
    intent: str
    success: bool
    latency_ms: float
    retries_used: int = 0
    tool_error_count: int = 0
    output_length: int = 0
    human_correction_flag: bool = False
    occurred_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    @property
    def day(self) -> date:
        return self.occurred_at.date()


@dataclass
class TaskQuality:
    """Derived soft-failure signal for a single task."""

    task_id: str
    intent: str
    success: bool
    retries_used: int
    tool_error_count: int
    latency_ms: float
    latency_p50: Optional[float]
    latency_p95: Optional[float]
    latency_norm: float
    output_length_anomaly: Optional[str]  # None | "short" | "long"
    human_correction_flag: bool
    retry_norm: float
    error_norm: float
    correction: float
    quality_score: float
    soft_failure: bool

    def as_log_dict(self) -> Dict[str, object]:
        """Flat dict suitable for structured logging."""
        return {
            "task_id": self.task_id,
            "intent": self.intent,
            "success": self.success,
            "retries_used": self.retries_used,
            "tool_error_count": self.tool_error_count,
            "latency_ms": round(self.latency_ms, 3),
            "latency_p50": self.latency_p50,
            "latency_p95": self.latency_p95,
            "latency_norm": round(self.latency_norm, 4),
            "output_length_anomaly": self.output_length_anomaly,
            "human_correction_flag": self.human_correction_flag,
            "retry_norm": round(self.retry_norm, 4),
            "error_norm": round(self.error_norm, 4),
            "correction": self.correction,
            "quality_score": round(self.quality_score, 4),
            "soft_failure": self.soft_failure,
        }


@dataclass
class DailyTrend:
    """One day of the emitted series."""

    day: date
    tasks: int
    successes: int
    success_rate: float
    quality_trend: float          # mean quality_score across tasks
    quality_p10: float
    soft_failure_rate: float
    mean_retries: float
    mean_tool_errors: float
    correction_rate: float

    def as_log_dict(self) -> Dict[str, object]:
        return {
            "day": self.day.isoformat(),
            "tasks": self.tasks,
            "successes": self.successes,
            "success_rate": round(self.success_rate, 4),
            "quality_trend": round(self.quality_trend, 4),
            "quality_p10": round(self.quality_p10, 4),
            "soft_failure_rate": round(self.soft_failure_rate, 4),
            "mean_retries": round(self.mean_retries, 4),
            "mean_tool_errors": round(self.mean_tool_errors, 4),
            "correction_rate": round(self.correction_rate, 4),
        }


# ---------------------------------------------------------------------------
# Normalisers
# ---------------------------------------------------------------------------


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def retry_norm(retries_used: int) -> float:
    """0 retries -> 0.0, RETRY_SATURATION or more -> 1.0."""
    return _clamp(retries_used / RETRY_SATURATION)


def error_norm(tool_error_count: int) -> float:
    """Non-fatal tool errors, saturating at ERROR_SATURATION."""
    return _clamp(tool_error_count / ERROR_SATURATION)


def correction_norm(human_correction_flag: bool) -> float:
    return 1.0 if human_correction_flag else 0.0


def latency_norm(
    latency_ms: float,
    p50: Optional[float],
    p95: Optional[float],
) -> float:
    """Normalise latency against the intent's own distribution.

    Below p50 the task is free (0.0). At p95 it is fully penalised (1.0).
    Between p50 and p95 it interpolates linearly. Without a baseline we fall
    back to a saturating absolute scale so a single intent's history does not
    silently zero out the term.
    """
    if p50 is None or p95 is None or p50 <= 0:
        return _clamp(latency_ms / (LATENCY_P95_FRACTION * 1000.0))

    floor = LATENCY_P50_FRACTION * p50
    ceiling = max(LATENCY_P95_FRACTION * p95, floor + 1e-9)
    if latency_ms <= floor:
        return 0.0
    if latency_ms >= ceiling:
        return 1.0
    return _clamp((latency_ms - floor) / (ceiling - floor))


def output_length_anomaly(
    output_length: int,
    intent_lengths: Sequence[int],
) -> Optional[str]:
    """Flag outputs that are wildly short or long for this intent."""
    if not intent_lengths or output_length <= 0:
        return None
    median = statistics.median(intent_lengths)
    if median <= 0:
        return None
    ratio = output_length / median
    if ratio < LENGTH_LOW_RATIO:
        return "short"
    if ratio > LENGTH_HIGH_RATIO:
        return "long"
    return None


# ---------------------------------------------------------------------------
# Scorer
# ---------------------------------------------------------------------------


class QualityScorer:
    """Scores tasks and accumulates the daily quality_trend series."""

    def __init__(self) -> None:
        self._latencies: Dict[str, List[float]] = defaultdict(list)
        self._lengths: Dict[str, List[int]] = defaultdict(list)
        self