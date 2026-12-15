"""
near_miss.py — Soft-failure ("near-miss") detection for task telemetry.

Motivation
----------
A binary success/failure metric hides degradation: a run that succeeds on the
fourth retry, takes 6x the normal latency, burns 3x the tokens, or returns an
empty-but-successful payload all count as "success".  Over time the reported
success rate stays pinned at 100% while the system quietly rots.

This module adds four *independent* near-miss signals, emits one verdict per
run to ``metrics/near_misses.jsonl``, and exposes the aggregates needed by the
"Silent Degradation" dashboard widget.

Signals
-------
1. ``retry``            retry_count > 0 even though the run finally succeeded.
2. ``latency``          wall-clock latency > p95 of the trailing 7-day window
                        for the same ``task_type``.
3. ``spend``            token/cost spend > 1.5x the trailing 7-day median.
4. ``validation``       output validation warnings present, or the result was
                        empty while still marked successful.

A run is a near miss when at least one signal fires (``NEAR_MISS_MIN_SIGNALS``
is configurable).  Signals are reported independently so that a single
degradation mode cannot mask another.
"""

from __future__ import annotations

import json
import os
import statistics
import tempfile
import threading
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

__all__ = [
    "NearMissVerdict",
    "NearMissSignal",
    "score_run",
    "NearMissRecorder",
    "TrailingBaseline",
    "compute_health",
    "build_health_router",
    "silent_degradation_widget",
    "NEAR_MISS_RATE_RED_BAND",
]


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

NEAR_MISS_MIN_SIGNALS = 1
"""How many independent signals must fire for a run to count as a near miss."""

NEAR_MISS_RATE_RED_BAND = 0.15
"""Dashboard threshold: near_miss_rate above this paints the widget red."""

BASELINE_WINDOW_DAYS = 7
LATENCY_P95_QUANTILE = 0.95
SPEND_MEDIAN_MULTIPLIER = 1.5

NEAR_MISS_PATH = Path(os.environ.get("NEAR_MISS_METRICS", "metrics/near_misses.jsonl"))

SCHEMA_VERSION = "near_miss.v1"


class NearMissSignal:
    """Names of the four independent signals."""

    RETRY = "retry"
    LATENCY = "latency"
    SPEND = "spend"
    VALIDATION = "validation"

    ALL = (RETRY, LATENCY, SPEND, VALIDATION)


SIGNAL_DESCRIPTIONS: Dict[str, str] = {
    NearMissSignal.RETRY: "succeeded only after retries (retry_count > 0)",
    NearMissSignal.LATENCY: f"latency > p{int(LATENCY_P95_QUANTILE * 100)} of trailing "
                            f"{BASELINE_WINDOW_DAYS}-day window for task_type",
    NearMissSignal.SPEND: f"token/cost spend > {SPEND_MEDIAN_MULTIPLIER}x trailing median",
    NearMissSignal.VALIDATION: "output validation warnings or empty-but-successful result",
}


# --------------------------------------------------------------------------
# Verdict
# --------------------------------------------------------------------------

@dataclass
class NearMissVerdict:
    """Per-run near-miss assessment. One JSON line is written per verdict."""

    run_id: str
    task_type: str
    started_at: str
    success: bool
    is_near_miss: bool = False
    signal_count: int = 0
    signals: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    reasons: List[str] = field(default_factory=list)

    # Observed values, kept so the JSONL is self-describing for offline analysis.
    retry_count: int = 0
    latency_ms: Optional[float] = None
    cost_usd: Optional[float] = None
    tokens: Optional[int] = None
    output_chars: int = 0
    validation_warnings: List[str] = field(default_factory=list)

    # Baselines used at scoring time (``None`` => insufficient history).
    baseline: Dict[str, Optional[float]] = field(default_factory=dict)

    schema_version: str = SCHEMA_VERSION

    def to_jsonl(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), default=str, sort_keys=True)

    def signal_fired(self, name: str) -> bool:
        entry = self.signals.get(name) or {}
        return bool(entry.get("fired"))


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _as_dt(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def percentile(values: Sequence[float], q: float) -> Optional[float]:
    """Linear-interpolation percentile; ``None`` when there is no data."""
    vals = sorted(float(v) for v in values)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    pos = (len(vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(vals) - 1)
    frac = pos - lo
    return vals[lo] * (1 - frac) + vals[hi] * frac


def _run_get(run: Mapping[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in run and run[name] is not None:
            return run[name]
    return default


def _is_empty_output(run: Mapping[str, Any]) -> bool:
    """A result is 'empty' when it carries no usable payload."""
    for key in ("output", "result", "response", "payload", "text"):
        if key not in run:
            continue
        value = run[key]
        if value is None:
            return True
        if isinstance(value, str):
            if not value.strip():
                return True
        elif isinstance(value, (list, tuple, dict, set)):
            if len(value) == 0:
                return True
    # Explicit flag from the executor, if provided.
    if bool(_run_get(run, "empty_result", "is_empty", default=False)):
        return True
    return False


def _validation_warnings(run: Mapping[str, Any]) -> List[str]:
    raw =