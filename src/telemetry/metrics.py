"""Task telemetry: rich per-task metrics and near-miss detection.

Extends binary success/failure tracking with:

* wall-clock duration
* retry count
* token usage and USD cost
* tool-call count
* a ``near_miss`` flag, set when ``retries > 0`` OR the duration exceeds the
  95th percentile for that task type

Records are appended as JSON lines to ``metrics/tasks.jsonl`` and summarised
via the ``metrics report --window 7d`` CLI.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_METRICS_PATH = Path("metrics/tasks.jsonl")
DEFAULT_WINDOW = "7d"
NEAR_MISS_PERCENTILE = 95  # percentile threshold for duration-based near-miss
MIN_BASELINE_SAMPLES = 20  # minimum samples per type before using per-type p95

# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class TaskRecord:
    task_id: str
    task_type: str
    started_at: float
    ended_at: float
    duration_s: float
    success: bool
    retries: int
    input_tokens: int
    output_tokens: int
    cost_usd: float
    tool_calls: int
    near_miss: bool
    near_miss_reason: Optional[str] = None
    p95_threshold_s: Optional[float] = None


# ---------------------------------------------------------------------------
# Percentile helper
# ---------------------------------------------------------------------------

def percentile(values: list[float], q: float) -> Optional[float]:
    """Return the q-th percentile (0-100) using linear interpolation."""
    if not values:
        return None
    s = sorted(values)
    n = len(s)
    pos = (n - 1) * (q / 100.0)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return s[lo]
    frac = pos - lo
    return s[lo] + frac * (s[hi] - s[