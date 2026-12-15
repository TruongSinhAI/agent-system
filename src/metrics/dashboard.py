```python
#!/usr/bin/env python3
"""
metrics — dashboard widget for task-run telemetry.

Renders four panels:
  1. Latency p50/p95/p99 per task_type, with a sparkline of the p95 trend.
  2. token_cost and estimated $ per day, with a 7-day trend.
  3. retry_count histogram.
  4. "Silent failure" panel: tasks that exited 0 but produced empty output,
     sub-threshold output length, or triggered a validator warning.

Usage:
  metrics [--source PATH] [--window DAYS] [--min-bytes N] [--json]
  metrics --panel task-health [--source PATH] [--window DAYS]

`--json` emits a single machine-readable object on stdout for piping:
  metrics --json | jq '.panels.silent_failures[].task_id'

The same four signals are exposed as the `TaskHealthPanel` dashboard widget:
  system dashboard --panel task-health
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence

SPARK_RAMP = " .:-=+*#%@"
CURRENCY = os.environ.get("METRICS_CURRENCY", "USD")
PRICE_PER_1K = float(os.environ.get("METRICS_PRICE_PER_1K", "0.002"))

# Signal tuning — success rate is saturated at 100.0%, so the panel is built
# from four non-saturated signals instead.
TREND_DAYS = 7
BASELINE_DAYS = 30
FLAG_THRESHOLD = 0.20          # 7-day mean vs trailing 30-day baseline
EXPECTED_OUTPUT_BYTES = 2048   # reference length for the length-deviation proxy
TOOL_ERROR_WITHIN_SUCCESS_RATE = 0.02


# --------------------------------------------------------------------------- #
# model
# --------------------------------------------------------------------------- #
@dataclass
class TaskRun:
    task_id: str
    task_type: str
    started_at: str                 # ISO-8601
    duration_s: float
    exit_code: int
    output_bytes: int
    token_cost: int
    retry_count: int
    validator_warnings: List[str] = field(default_factory=list)
    turn_count: int = 0
    tool_errors: int = 0


# --------------------------------------------------------------------------- #
# loading
# --------------------------------------------------------------------------- #
def load_runs(path: Optional[str]) -> List[TaskRun]:
    if not path:
        return []
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    rows = raw.get("runs", raw) if isinstance(raw, dict) else raw
    return [
        TaskRun(
            task_id=r["task_id"],
            task_type=r.get("task_type", "unknown"),
            started_at=r["started_at"],
            duration_s=float(r.get("duration_s", 0.0)),
            exit_code=int(r.get("exit_code", 0)),
            output_bytes=int(r.get("output_bytes", 0)),
            token_cost=int(r.get("token_cost", 0)),
            retry_count=int(r.get("retry_count", 0)),
            validator_warnings=list(r.get("validator_warnings", [])),
            turn_count=int(r.get("turn_count", r.get("retry_count", 0))),
            tool_errors=int(r.get("tool_errors", 0)),
        )
        for r in rows
    ]


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * (pct / 100.0)
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return ordered[lo] * (1 - frac) + ordered[hi] * frac


def sparkline(values: Sequence[float]) -> str:
    if not values:
        return ""
    lo, hi = min(values), max(values)
    span = hi - lo
    out = []
    for v in values:
        if span <= 0:
            idx = len(SPARK_RAMP) // 2
        else:
            idx = int((v - lo) / span * (len(SPARK_RAMP) - 1))
        out.append(SPARK_RAMP[idx])
    return "".join(out)


def money(amount: float) -> str:
    return f"{CURRENCY} {amount:,.2f}"


def day_of(run: TaskRun) -> str:
    return run.started_at[:10]


def days_back(window: int) -> List[str]:
    today = date.today()
    return [(today - timedelta(days=i)).isoformat() for i in range(window - 1, -1, -1)]


def mean(values: Sequence[float]) -> float:
    return statistics.fmean(values) if values else 0.0


def daily_series(
    runs: Sequence[TaskRun],
    window: int,
    pick,
    fill: float = 0.0,
) -> List[float]:
    """Per-day value of `pick(run)` over the last `window` days."""
    bucket: Dict[str, List[float]] = defaultdict(list)
    for r in runs:
        bucket[day_of(r)].append(pick(r))
    return [mean(bucket[d]) if bucket.get(d) else fill for d in days_back(window)]


def signal_flag(
    series: Sequence[float],
    window: int = TREND_DAYS,
    baseline_days: int = BASELINE_DAYS,
    threshold: float = FLAG_THRESHOLD,
) -> Dict[str, Any]:
    """Compare the 7-day mean against the trailing 30-day baseline.