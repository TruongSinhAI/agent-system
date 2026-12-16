```python
"""Terminal dashboard CLI command.

Renders four panels beyond the current totals:
  1. latency p50/p95 per task type
  2. token cost per task type with week-over-week delta
  3. KB retrieval hit-rate trend
  4. 'no-signal' warning when failures == 0 for 7+ days

`metrics quality` adds a leading-indicator widget. Because the failure rate
is saturated at 0%, lagging signals (failure counts, error totals) carry no
information, so the widget reports instead:

  * p50/p95 task duration
  * retry count per task
  * tokens-per-task trend
  * tool-call count per task
  * a 'silent failure' detector flagging tasks that return empty/null output
    or complete in <100ms

Every metric is rendered as a 7-day sparkline plus a red/amber/green flag.

`--json` emits the same data as machine-readable output for piping into
existing monitoring.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence

NO_SIGNAL_DAYS = 7
TREND_DAYS = 14
SPARK_DAYS = 7
SILENT_FAILURE_MS = 100.0

_SPARK = "▁▂▃▄▅▆▇█"

# red/amber/green thresholds; all metrics are "higher is worse" unless noted.
THRESHOLDS: Dict[str, Dict[str, float]] = {
    "duration_p95_ms": {"amber": 5_000.0, "red": 10_000.0},
    "duration_p50_ms": {"amber": 1_500.0, "red": 4_000.0},
    "retries_per_task": {"amber": 0.5, "red": 1.0},
    "tokens_per_task_delta_pct": {"amber": 25.0, "red": 50.0},
    "tool_calls_per_task": {"amber": 6.0, "red": 10.0},
    "silent_failures": {"amber": 1, "red": 3},
}

FLAGS = ("green", "amber", "red")


# --------------------------------------------------------------------------
# data access
# --------------------------------------------------------------------------

def _load_runs(store: Any, since: date) -> List[Dict[str, Any]]:
    return [r for r in store.query(since=since) if not r.get("replay")]


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((pct / 100.0) * (len(ordered) - 1))))
    return ordered[idx]


def _daily_buckets(
    runs: Sequence[Dict[str, Any]], today: date, days: int
) -> Dict[date, List[Dict[str, Any]]]:
    buckets: Dict[date, List[Dict[str, Any]]] = {}
    for run in runs:
        buckets.setdefault(run["day"], []).