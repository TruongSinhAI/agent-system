```python
"""Multi-dimensional task scoring and daily quality reporting.

This module replaces the previous binary (pass/fail) notion of task success with
a multi-dimensional scoring layer. Every task execution records:

    * ``latency_ms``                 - wall clock duration of the task
    * ``token_cost``                 - total tokens consumed (input + output)
    * ``retry_count``                - number of retries performed
    * ``tool_error_count``           - non-fatal tool errors that were recovered from
    * ``user_correction_required``   - whether a human had to correct the output
    * ``output_quality_score``       - 0-10 score from a lightweight judge rubric
                                      (completeness, relevance, formatting)

On top of that, a *silent failure* is derived: a task that **reported success**
but either recovered from ``>= 2`` tool errors or scored ``< 6`` on quality.

Call :func:`write_daily_report` (or use :class:`QualityAggregator`) at the end of
a run to emit ``quality_report.json`` containing p50/p95 latency, cost per task
and the silent-failure flag.

Only the standard library is used.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

__all__ = [
    "RubricWeights",
    "RubricScores",
    "LightweightJudge",
    "TaskMetrics",
    "TaskRecord",
    "QualityAggregator",
    "write_daily_report",
    "percentile",
    "SILENT_FAILURE_TOOL_ERROR_THRESHOLD",
    "SILENT_FAILURE_QUALITY_THRESHOLD",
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

#: Default name of the emitted report file.
DEFAULT_REPORT_FILENAME = "quality_report.json"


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