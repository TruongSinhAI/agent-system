#!/usr/bin/env python3
"""Composite per-task quality scoring.

The old pipeline only recorded a binary ``success`` flag.  Because ~100% of
tasks were marked successful, that flag carried almost no information: it could
not distinguish a task that finished in 400ms with one retry and a passing
downstream check from one that took 90s, burned 40k tokens, was reworked three
times, and still "succeeded".

This module replaces the flag with a continuous, normalized 0-1 quality score
built as a weighted blend of four signals:

    latency vs. task-type median          30%
    token / cost efficiency               20%
    retry_or_rework_count                 25%
    downstream_verification_passed        25%

Every scored task is appended to ``metrics/quality_log.jsonl`` and the same
score is written back onto the task result record under the ``quality_score``
field, so the dashboard and the digest pick it up automatically.

CLI:
    metrics/quality_score.py --report daily
    metrics/quality_score.py --score --input result.json
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

QUALITY_FIELD = "quality_score"
QUALITY_COMPONENTS_FIELD = "quality_components"

DEFAULT_LOG_PATH = os.path.join("metrics", "quality_log.jsonl")

WEIGHTS: Dict[str, float] = {
    "latency": 0.30,
    "cost": 0.20,
    "rework": 0.25,
    "verification": 0.25,
}

assert abs(sum(WEIGHTS.values()) - 1.0) < 1e-9, "weights must sum to 1.0"

# Fallback medians (ms / tokens) used when the log has not yet accumulated
# enough samples for a task type.  Overridden by observed data at runtime.
DEFAULT_MEDIANS: Dict[str, Dict[str, float]] = {
    "chat": {"latency_ms": 2_000.0, "tokens": 1_200.0},
    "code_gen": {"latency_ms": 20_000.0, "tokens": 8_000.0},
    "code_review": {"latency_ms": 12_000.0, "tokens": 6_000.0},
    "retrieval": {"latency_ms": 1_500.0, "tokens": 900.0},
    "tool_call": {"latency_ms": 3_000.0, "tokens": 1_500.0},
    "default": {"latency_ms": 8_000.0, "tokens": 4_000.0},
}

# Rework penalty saturates here: 3+ retries/reworks scores 0 on that axis.
REWORK_SATURATION = 3.0


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolation percentile over an already-ordered-or-not list."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * _clamp(pct, 0.0, 1.0)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(ordered[lo])
    frac = pos - lo
    return float(ordered[lo] * (1.0 - frac) + ordered[hi] * frac)


def task_signature(record: Mapping[str, Any]) -> str:
    """Stable signature used to group comparable tasks together."""
    task_type =