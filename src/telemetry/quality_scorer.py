```python
"""quality/scoring.py

Quality scoring for agent tasks.

The raw success rate is binary and saturates at 100%, so it carries no signal.
This module derives a single `QualityScore` in [0, 100] per task from four
weighted signals, persists every score to `metrics/quality.db`, and exposes a
`sysctl metrics` CLI for windowed reporting and worst-signature triage.

Signals
-------
a. validity      -- schema/parse check passed (1.0) or failed (0.0).
b. confidence    -- verifier pass (1.0) or self-reported confidence in [0, 1].
c. retry         -- retry/repair count; 0 retries = full marks, decaying as
                    1 / (1 + retries).
d. latency       -- latency against the p95 baseline for that task_signature;
                    at-or-under baseline = full marks, over baseline the ratio
                    baseline / latency.

Aggregation
-----------
`QualityScore = 100 * (W_VALIDITY * validity
                     + W_CONFIDENCE * confidence
                     + W_RETRY * retry
                     + W_LATENCY * latency)`

CLI
---
`sysctl metrics --window 7d`
    prints p50/p95 latency, token cost per task, retry rate and mean
    QualityScore over the trailing window.
`sysctl metrics --worst 10`
    prints the lowest-scoring task signatures over the trailing window.
"""

from __future__ import annotations

import argparse
import math
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

# --- configuration ---------------------------------------------------------

DB_PATH = Path(os.environ.get("SYSTCTL_QUALITY_DB", "metrics/quality.db"))

W_VALIDITY = 0.35
W_CONFIDENCE = 0.25
W_RETRY = 0.20
W_LATENCY = 0.20

# Latency at or below the signature p95 baseline scores full marks; the decay
# floor keeps a pathological run from scoring exactly zero.
LATENCY_FLOOR = 0.10

SCHEMA_VERSION = 1


# --- helpers ----------------------------------------------------------------

def task_signature(prompt_text: str) -> str:
    """Stable signature for a task family: whitespace-folded, lowercased prompt."""
    return " ".join(prompt_text.lower().split())[:120]


def parse_window(spec: str) -> timedelta:
    """Parse a window spec such as `7d`, `36h`, `30m` or `90s`."""
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    text = spec.strip().lower()
    if not text:
        raise ValueError("empty window spec")
    unit = text[-1]
    if unit not in units:
        raise ValueError(f"unknown window unit in {spec!r}")
    try:
        magnitude = float(text[:-1])
    except ValueError as exc:
        raise ValueError(f"bad window spec {spec!r}") from exc
    return timedelta(seconds=magnitude * units[unit])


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


# --- signals ----------------------------------------------------------------

def validity_signal(schema_ok: bool) -> float:
    return 1.0 if schema_ok else 0.0


def confidence_signal(confidence: float | None, verifier_passed: bool | None) -> float:
    """Verifier pass dominates; otherwise use the self-reported confidence."""
    if verifier_passed is True:
        return 1.0
    if verifier_passed is False:
        return 0.0
    if confidence is None:
        return 0.0
    return max(0.0