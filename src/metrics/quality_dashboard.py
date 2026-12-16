```python
"""Terminal dashboard CLI command.

`metrics dashboard` renders a terminal panel (and, with `--html PATH`, an
optional HTML report) built from five widgets:

  1. throughput sparkline of tasks/hour over the last 24h
  2. latency p50/p95/p99 per task type
  3. retry-and-recovery count (tasks that succeeded only after a retry)
  4. token cost per successful task, trended week-over-week
  5. knowledge retrieval hit rate (% of tasks where a KB entry was injected
     and actually used)

The old single-line "Success rate: 100.0%" headline is replaced by a
composite Quality Index:

    QI = 0.4 * (1 - retry_rate) + 0.3 * latency_score + 0.3 * kb_hit_rate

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
import html
import json
import statistics
import sys
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

NO_SIGNAL_DAYS = 7
TREND_DAYS = 14
SPARK_DAYS = 7
SILENT_FAILURE_MS = 100.0
THROUGHPUT_HOURS = 24

# Composite Quality Index weights (must sum to 1.0).
QI_WEIGHTS = {"retry": 0.4, "latency": 0.3, "kb": 0.3}
QI_BANDS = {"green": 0.85, "amber": 0.60}

_SPARK = "▁▂▃▄▅▆▇█"

# red/amber/green thresholds; all metrics are "higher is worse" unless noted.
THRESHOLDS: Dict[str, Dict[str, float]] = {
    "duration_p95_ms": {"amber": 5_000.0, "red": 10_000.0},
    "duration_p50_ms": {"amber": 1_500.0, "red": 4_000.0},
    "retries_per_task": {"amber": 0.5, "red": 1.0},
    "tokens_per_task_delta_pct": {"amber": 25.0, "red": 50.0},
    "tool_calls_per_task": {"amber": 6.0, "red": 10.0},
    "silent_failures": {"amber": 1, "red": 3},
    "kb_hit_rate": {"amber": 0.70, "red": 0.40},
    "quality_index": {"amber": 0.60, "red": 0.40},
}

FLAGS = ("green", "amber", "red")
_FLAG_CHAR = {"green": "●", "amber": "●", "red": "●"}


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
        buckets.setdefault(run["day"], []).append(run)
    return {today - timedelta(days=i): buckets.get(today - timedelta(days=i), [])
            for i in range(days - 1, -1, -1)}


def _hourly_buckets(
    runs