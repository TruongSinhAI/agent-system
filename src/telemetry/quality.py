"""Multi-dimensional task scoring and daily quality reporting.

This module replaces the previous binary (pass/fail) notion of task success with
a multi-axis telemetry layer. Success rate is saturated at 100% and therefore
carries no signal, so every task execution records the following axes:

    * ``latency_ms``                 - wall clock duration of the task
    * ``tokens_in`` / ``tokens_out`` - input and output tokens consumed
    * ``cost_usd``                   - billed cost for the task
    * ``retry_count``                - number of retries performed
    * ``tool_call_count``            - total tool invocations (fatal or not)
    * ``self_critique_score``        - 0-10 score from a lightweight judge rubric
                                      (completeness, relevance, formatting)
    * ``user_correction``            - True when the same ``task_id`` is re-run
                                      within ``USER_CORRECTION_WINDOW_SECONDS``

Call :func:`record` at the end of every task to append one JSON line to
``data/metrics/daily.jsonl``, and serve :func:`health_quality_payload` from
``GET /health/quality`` to expose 7-day p50/p95 latency, cost per task and
retry rate per task type.

Only the standard library is used.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "RubricWeights",
    "RubricScores",
    "LightweightJudge",
    "TaskMetrics",
    "TaskRecord",
    "QualityAggregator",
    "TelemetryCollector",
    "record",
    "write_daily_report",
    "health_quality_payload",
    "percentile",
    "SILENT_FAILURE_TOOL_ERROR_THRESHOLD",
    "SILENT_FAILURE_QUALITY_THRESHOLD",
    "USER_CORRECTION_WINDOW_SECONDS",
    "DAILY_METRICS_PATH",
    "HEALTH_WINDOW_DAYS",
]

# --------------------------------------------------------------------------- #
# Thresholds
# --------------------------------------------------------------------------- #

#: A task that reported success but recovered from at least this many non-fatal
#: tool errors is considered a silent failure.
SILENT_FAILURE_TOOL_ERROR_THRESHOLD = 2

#: A task that reported success but scored below this on the 0-10 quality rubric
#: is considered a silent failure.
SILENT_FAILURE_QUALITY_THRESHOLD = 6.0

#: A re-run of the same ``task_id`` inside this window counts as a user
#: correction of the previous attempt.
USER_CORRECTION_WINDOW_SECONDS = 600

#: Default name of the emitted report file.
DEFAULT_REPORT_FILENAME = "quality_report.json"

#: Daily append-only telemetry sink.
DAILY_METRICS_PATH = Path("data/metrics/daily.jsonl")

#: Window served by ``GET /health/quality``.
HEALTH_WINDOW_DAYS = 7


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def percentile(values: Sequence[float], pct: float) -> Optional[float]:
    """Return the ``pct``-th percentile (0-100) using linear interpolation.

    Returns ``None`` for an empty sequence so that missing data is visible in
    the report instead of being silently reported as ``0``.
    """
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 4)
    position = (len(ordered) - 1) * (float(pct) / 100.0)
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return round(ordered[low], 4)
    weight = position - low
    return round(ordered[low] * (1 - weight) + ordered[high] * weight, 4)


def _safe_div(numerator: float, denominator: float) -> Optional[float]:
    if not denominator:
        return None
    return round(numerator / denominator, 6)


def _mean(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    return round(sum(float(v) for v in values) / len(values), 4)


def _clamp(value: float, low: float = 0.0, high: float = 10.0) -> float:
    return max(low, min(high, value))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _parse_iso(raw: str) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value).lower()).strip("_") or "unknown"


# --------------------------------------------------------------------------- #
# Lightweight judge rubric
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class RubricWeights:
    """Weights applied to the three rubric dimensions (must sum to 1.0)."""

    completeness: float = 0.50
    relevance: float = 0.30
    formatting: float = 0.20

    def __post_init__(self) -> None:
        total = self.completeness + self.relevance + self.formatting
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"rubric weights must sum to 1.0, got {total}")


@dataclass
class RubricScores:
    """Per-dimension judge output, all on a 0-10 scale."""

    completeness: float = 0.0
    relevance: float = 0.0
    formatting: float = 0.0

    def weighted(self, weights: RubricWeights) -> float:
        return _clamp(
            self.completeness * weights.completeness
            + self.relevance * weights.relevance
            + self.formatting * weights.formatting
        )


class LightweightJudge:
    """Deterministic rubric judge; no network, no model calls."""

    def __init__(self, weights: RubricWeights | None = None) -> None:
        self.weights = weights or RubricWeights()

    def score(self, scores: RubricScores) -> float:
        return scores.weighted(self.weights)


# --------------------------------------------------------------------------- #
# Task telemetry
# --------------------------------------------------------------------------- #


@dataclass
class TaskMetrics:
    """Raw per-task telemetry axes."""

    latency_ms: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    retry_count: int = 0
    tool_call_count: int = 0
    tool_error_count: int = 0
    self_critique_score: float = 0.0

    @property
    def tokens_total(self) -> int:
        return int(self.tokens_in) + int(self.tokens_out)


@dataclass
class TaskRecord:
    """One emitted telemetry line."""

    task_id: str
    task_type: str
    ts: str
    ok: bool
    metrics: TaskMetrics
    user_correction: bool = False
    silent_failure: bool = False

    def to_jsonl(self) -> str:
        payload = asdict(self)
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))


# --------------------------------------------------------------------------- #
# Aggregation
# --------------------------------------------------------------------------- #


class QualityAggregator:
    """In-memory aggregator over a stream of :class:`TaskRecord` objects."""

    def __init__(self) -> None:
        self._records: List[TaskRecord] = []

    def add(self, record: TaskRecord) -> None:
        self._records.append(record)

    def extend(self, records: Iterable[TaskRecord]) -> None:
        self._records.extend(records)

    def __len__(self) ->