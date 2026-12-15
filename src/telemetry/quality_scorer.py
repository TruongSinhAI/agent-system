"""quality/scoring.py

Post-task quality scoring for agent tasks.

The raw success flag is binary and saturates at 100%, so it carries no signal.
This module derives a single `QualityScore` in [0, 100] per completed task from
four weighted signals, appends every score to `.system/quality.jsonl`, and
exposes `quality_report(days=7)` plus a `sysctl quality` CLI for windowed
reporting and worst-task triage.

Signals
-------
a. verification -- an independent check/assertion ran and passed (1.0), ran and
                    failed (0.0), or never ran (partial credit for a self-reported
                    confidence in [0, 1], else 0.0).
b. retries      -- count of repeated identical tool calls; 0 repeats = full marks,
                    decaying as 1 / (1 + repeats).
c. latency      -- latency against the p50 baseline for that task type; at-or-under
                    baseline = full marks, over baseline the ratio baseline / latency.
d. sanity       -- output sanity: empty output, truncated output and error strings
                    in stdout each cost a fixed share of the signal.

Aggregation
-----------
`QualityScore = 100 * (W_VERIFICATION * verification
                     + W_RETRIES * retries
                     + W_LATENCY * latency
                     + W_SANITY * sanity)`

Reporting
---------
`quality_report(days=7)` returns the per-task-type mean score and the bottom
decile of tasks over the trailing window. The daily report pairs the success
line with a mean-quality line, e.g.::

    Success rate: 100.0%
    Mean quality: 87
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

QUALITY_PATH = Path(os.environ.get("SYSTCTL_QUALITY_LOG", ".system/quality.jsonl"))

W_VERIFICATION = 0.35
W_RETRIES = 0.20
W_LATENCY = 0.25
W_SANITY = 0.20

# Latency at or below the task-type p50 baseline scores full marks; the decay
# floor keeps a pathological run from scoring exactly zero.
LATENCY_FLOOR = 0.10

# Sanity deductions, applied cumulatively against the 1.0 sanity signal.
SANITY_EMPTY_PENALTY = 0.60
SANITY_TRUNCATED_PENALTY = 0.35
SANITY_ERROR_PENALTY = 0.30

ERROR_MARKERS = (
    "Traceback (most recent call last)",
    "Command not found",
    "Permission denied",
    "No such file or directory",
    "Segmentation fault",
)

QUALITY_SCHEMA_VERSION = 2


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


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- signals ----------------------------------------------------------------

def verification_signal(verified: bool | None, confidence: float | None) -> float:
    """An independent check dominates; otherwise use self-reported confidence."""
    if verified is True:
        return 1.0
    if verified is False:
        return 0.0
    if confidence is None:
        return 0.0
    return max(0.0, min(1.0, float(confidence)))


def retry_signal(repeated_identical_calls: int) -> float:
    """0 repeated identical tool calls scores full marks; repeats decay the score."""
    repeats = max(0, int(repeated_identical_calls))
    return 1.0 / (1.0 + repeats)


def latency_signal(latency_s: float | None, p50_baseline_s: float | None) -> float:
    """At-or-under the task-type p50 baseline scores full marks."""
    if not latency_s or latency_s <= 0:
        return LATENCY_FLOOR
    if not p50_baseline_s or p50_baseline_s <= 0:
        return LATENCY_FLOOR
    if latency_s <= p50_baseline_s:
        return 1.0
    return max(LATENCY_FLOOR, p50_baseline_s / latency_s)


def sanity_signal(
    output: str | None,
    stdout: str | None,
    truncated: bool = False,
) -> float:
    """Deduct for empty output, truncation and error strings in stdout."""
    score = 1.0
    if not (output or "").strip() and not (stdout or "").strip():
        score -= SANITY_EMPTY_PENALTY
    if truncated:
        score -= SANITY_TRUNCATED_PENALTY
    haystack = stdout or ""
    if any(marker in haystack for marker in ERROR_MARKERS):
        score -= SANITY_ERROR_PENALTY
    return max(0.0, score)


# --- scoring ----------------------------------------------------------------

@dataclass
class QualityScore:
    task_id: str
    task_type: str
    score: float
    verification: float
    retries: float
    latency: float
    sanity: float
    success: bool
    latency_s: float | None
    ts: str = field(default_factory=lambda: _now().isoformat())