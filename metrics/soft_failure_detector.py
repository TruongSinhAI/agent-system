```python
"""metrics.py — task telemetry, near-miss detection, and reporting.

Near-miss detection exists so that '100% success' stops being a blind spot:
a task can finish green and still have been one bad turn away from failing.

Every completed task is scored on four soft-failure signals:

  1. retries > 0
  2. duration > 3x the p95 duration for that task_type
  3. output validation warnings, or a truncated / empty output
  4. a human correction or re-run within 10 minutes of completion

Each signal contributes a severity in [0, 1]; the weighted combination is
clamped to [0, 1] and emitted as a ``soft_failure`` event in
``metrics/events.jsonl`` whenever it is non-zero.

On top of that, a daily threshold check compares each task_type's
soft-failure rate against SOFT_FAILURE_RATE_THRESHOLD (5%). When a task_type
breaches it, an item is opened in ``metrics/improvement_queue.jsonl`` so the
signal turns into work rather than a number nobody reads.

``metrics report`` prints success rate, soft-failure rate, p50/p90 latency and
mean tokens per task, grouped by task_type.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

METRICS_DIR = os.environ.get("METRICS_DIR", "metrics")
TASKS_LOG = os.path.join(METRICS_DIR, "tasks.jsonl")
EVENTS_LOG = os.path.join(METRICS_DIR, "events.jsonl")
IMPROVEMENT_QUEUE = os.path.join(METRICS_DIR, "improvement_queue.jsonl")

# Signal 2: duration is a near-miss past 3x the p95 for the task_type.
DURATION_MULTIPLE = 3.0

# Signal 4: a human correction/re-run inside this window counts as a near-miss.
CORRECTION_WINDOW_S = 10 * 60.0

# Daily threshold: a task_type whose soft-failure rate exceeds this opens an
# improvement-queue item.
SOFT_FAILURE_RATE_THRESHOLD = 0.05

# Minimum tasks in a day before a rate is trusted (avoids 1-of-2 noise).
MIN_DAILY_TASKS = 5

# Weights per signal. Deliberately unequal: a retry or a human correction is a
# stronger near-miss than a chatty validator.
WEIGHTS = {
    "retry": 1.0,
    "duration": 1.0,
    "output": 0.8,
    "correction": 1.0,
}

# Latency percentiles reported by `metrics report`.
LATENCY_PERCENTILES = (50, 90)


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------

@dataclass
class TaskRecord:
    """One completed task, as handed to the metrics layer."""

    task_id: str
    task_type: str
    success: bool
    duration_s: float
    tool_call_count: int
    retry_count: int = 0
    tokens: int = 0
    confidence: float = 1.0
    validation_warnings: List[str] = field(default_factory=list)
    output_chars: int = 0
    output_truncated: bool = False
    # Epoch seconds at which a human corrected or re-ran this task, if any.
    correction_at: Optional[float] = None
    started_at: float = field(default_factory=time.time)

    @property
    def completed_at(self) -> float:
        return self.started_at + self.duration_s

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["validation_warning_count"] = len(self.validation_warnings)
        return d


# --------------------------------------------------------------------------
# Small statistics helpers
# --------------------------------------------------------------------------

def _percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile; 0.0 on empty input."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(ordered[int(pos)])
    frac = pos - lo
    return float(ordered[lo] * (1 - frac) + ordered[hi] * frac)


def _median(values: Sequence[float]) -> float:
    return float(statistics.median(values)) if values else 0.0


def _mean(values: Sequence[float]) -> float:
    return float(sum(values) / len(values)) if values else 0.0


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


# --------------------------------------------------------------------------
# Baselines: p95 durations are computed per task_type from history
# --------------------------------------------------------------------------

class Baselines:
    """Per-task_type median tool calls and p95 duration, from past tasks."""

    def __init__(self,