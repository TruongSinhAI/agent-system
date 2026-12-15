"""quality/scoring.py

Post-execution quality scoring for agent tasks.

The raw success flag is binary and saturates at 100%, so it carries no signal.
This module runs alongside it and derives a single quality score in [0, 1] per
completed task from four checks, appends every score to
`telemetry/quality.jsonl`, and exposes `score_distribution(task_type)` for
reporting plus a `sysctl quality` CLI.

Checks
------
a. output     -- output is non-empty after stripping (1.0) or empty (0.0).
b. length     -- output length within [0.2x, 5x] of the median length for that
                 task_type; outside the band the score decays toward 0.
c. clean      -- no truncation/error markers ('Traceback', 'TODO', '...') in the
                 output; one marker costs an equal share of the signal.
d. calls      -- tool-call count within the p95 of the task_type baseline; at or
                 under p95 scores 1.0, above it the ratio p95 / calls.

Aggregation
-----------
`quality = 0.25 * output + 0.25 * length + 0.25 * clean + 0.25 * calls`

A task can therefore be `status=success` and still `quality=low`: the runner
keeps the success flag untouched and attaches the quality tier.

Reporting
---------
`score_distribution(task_type)` returns the count, mean, min, max, p10/p50/p90
and the low/ok/high bucket counts for a task type over the trailing window.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

# --- configuration ---------------------------------------------------------

QUALITY_PATH = Path(os.environ.get("SYSTCTL_QUALITY_LOG", "telemetry/quality.jsonl"))

W_OUTPUT = 0.25
W_LENGTH = 0.25
W_CLEAN = 0.25
W_CALLS = 0.25

# Length band, as a multiple of the task-type median output length.
LENGTH_LOW_RATIO = 0.2
LENGTH_HIGH_RATIO = 5.0

# Truncation / error markers scanned for in the output.
ERROR_MARKERS = (
    "Traceback",
    "TODO",
    "...",
)

QUALITY_LOW = 0.40
QUALITY_OK = 0.75

QUALITY_SCHEMA_VERSION = 3


# --- helpers ----------------------------------------------------------------

def task_type(prompt_text: str) -> str:
    """Stable task-type key: whitespace-folded, lowercased prompt prefix."""
    return " ".join(prompt_text.lower().split())[:120]


def parse_days(spec: int | str) -> timedelta:
    """Parse a window spec such as `7`, `7d`, `36h`, `30m` or `90s`."""
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    text = str(spec).strip().lower()
    if not text:
        raise ValueError("empty window spec")
    if text[-1] in units:
        unit, magnitude = text[-1], text[:-1]
    else:
        unit, magnitude = "d", text
    try:
        value = float(magnitude)
    except ValueError as exc:
        raise ValueError(f"bad window spec {spec!r}") from exc
    return timedelta(seconds=value * units[unit])


def percentile(values: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile; q in [0, 1]."""
    if not values:
        return 0.0
    xs = sorted(values)
    pos = (len(xs) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo == hi:
        return xs[int(pos)]
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def median(values: Sequence[float]) -> float:
    """Median of a sequence; 0.0 when empty."""
    return percentile(values, 0.5)


def p95(values: Sequence[float]) -> float:
    """p95 of a sequence; 0.0 when empty."""
    return percentile(values, 0.95)


def quality_tier(score: float) -> str:
    """Map a [0, 1] score onto the low/ok/high tier labels."""
    if score < QUALITY_LOW:
        return "low"
    if score < QUALITY_OK:
        return "ok"
    return "high"


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- checks -----------------------------------------------------------------

def output_signal(output: str | None) -> float:
    """Non-empty output scores 1.0; empty or whitespace-only scores 0.0."""
    return 1.0 if (output or "").strip() else 0.0


def length_signal(output: str | None, median_length: float | None) -> float:
    """Length within [0.2x, 5x] of the task-type median scores full marks."""
    length = len(output or "")
    if not median_length or median_length <= 0:
        return 1.0
    low = LENGTH_LOW_RATIO * median_length
    high = LENGTH_HIGH_RATIO * median_length
    if low <= length <= high:
        return 1.0
    if length < low:
        return max(0.0, length / low)
    return max(0.0, high / length)


def clean_signal(output: str | None) -> float:
    """No truncation/error markers scores 1.0; each distinct marker costs a share."""
    haystack = output or ""
    hits = sum(1 for marker in ERROR_MARKERS if marker in haystack)
    if not hits:
        return 1.0
    return max(0.0, 1.0 - hits / float(len(ERROR_MARKERS)))


def calls_signal(tool_calls: int | None, p95_baseline: float | None) -> float:
    """Tool-call count within the task-type p95 baseline scores full marks."""
    calls = max(0, int(tool_calls or 0))
    if not p95_baseline or p95_baseline <= 0:
        return 1.0
    if calls <= p95_baseline:
        return