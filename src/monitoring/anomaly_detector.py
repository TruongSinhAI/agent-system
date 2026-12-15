```python
#!/usr/bin/env python3
"""Rolling-baseline anomaly detector for task pipeline metrics.

Runs on a 15-minute cron. For the just-closed window it computes z-scores of

  * task volume            (count of tasks started)
  * p95 latency            (milliseconds)
  * per-type failure rate  (failed / total, per task type)

against a 7-day trailing mean/stddev of the same window-level statistics, then

  * emits an alert when |z| > 2.5 for volume or p95 latency,
  * emits an alert when |z| > 2.5 for a task type's failure rate,
  * emits an alert when any task type's failure rate exceeds 5% in two
    consecutive windows.

Alerts are appended to ``alerts.jsonl`` and are readable through the CLI:

    metrics alerts --since 24h

Cron (15-minute cadence, ``/etc/cron.d/metrics-anomaly``):

    */15 * * * *  metrics-agent  detect  >> /var/log/metrics-anomaly.log 2>&1

Environment:
    TASKS_LOG      path to the task event log (JSON lines).  Default: tasks.jsonl
    ALERTS_FILE    path to the alert sink.                   Default: alerts.jsonl
    BASELINE_DAYS  trailing baseline window in days.         Default: 7
    Z_THRESHOLD    |z| cutoff.                               Default: 2.5
    FAILURE_RATE   consecutive-window failure-rate floor.    Default: 0.05
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

WINDOW_MINUTES = 15
WINDOW_SECONDS = WINDOW_MINUTES * 60
BASELINE_DAYS = float(os.environ.get("BASELINE_DAYS", "7"))
BASELINE_WINDOWS = int(BASELINE_DAYS * 24 * 60 / WINDOW_MINUTES)  # 672
Z_THRESHOLD = float(os.environ.get("Z_THRESHOLD", "2.5"))
FAILURE_RATE = float(os.environ.get("FAILURE_RATE", "0.05"))
CONSECUTIVE_WINDOWS = 2
TASKS_LOG = Path(os.environ.get("TASKS_LOG", "tasks.jsonl"))
ALERTS_FILE = Path(os.environ.get("ALERTS_FILE", "alerts.jsonl"))

METRIC_VOLUME = "task_volume"
METRIC_LATENCY = "p95_latency_ms"
METRIC_FAILURE = "failure_rate"


# --------------------------------------------------------------------------
# event loading
# --------------------------------------------------------------------------


@dataclass
class TaskEvent:
    ts: datetime
    task_type: str
    latency_ms: Optional[float]
    failed: bool


def _parse_ts(value) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_events(path: Path, since: datetime) -> List[TaskEvent]:
    """Read task events from ``path`` newer than ``since``."""
    events: List[TaskEvent] = []
    if not path.exists():
        return events
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                print(f"[warn] {path}:{lineno}: bad json, skipped", file=sys.stderr)
                continue
            ts = _parse_ts(rec.get("ts") or rec.get("timestamp"))
            if ts is None or ts < since:
                continue
            latency = rec.get("latency_ms")
            events.append(
                TaskEvent(
                    ts=ts,
                    task_type=str(rec.get("task_type") or "unknown"),
                    latency_ms=float(latency) if latency is not None else None,
                    failed=bool(rec.get("failed") or rec.get("status") == "failed"),
                )
            )
    events.sort(key=lambda e: e.ts)
    return events


# --------------------------------------------------------------------------
# window aggregation
# --------------------------------------------------------------------------


@dataclass
class WindowStats:
    start: datetime
    volume: int = 0
    latencies: List[float] = field(default_factory=list)
    by_type_total: Dict[str, int] = field(default_factory=lambda: defaultdict(int))
    by_type_failed: Dict[str, int] = field(default_factory=lambda: defaultdict(int))

    @property
    def p95_latency_ms(self) -> Optional[float]:
        if not self.latencies:
            return None
        ordered = sorted(self.latencies)
        idx = min(len(ordered) - 1, int(math.ceil(0.95 * len(ordered))) - 1)
        return ordered[max(idx, 0)]

    def failure_rate(self, task_type: str) -> Optional[float]:
        total = self.by_type_total.get(task_type, 0)
        if total == 0:
            return None
        return self.by_type_failed.get(task_type, 0) / total

    def failure_rates(self) -> Dict[str, float]:
        return {
            t: self.by_type_failed.get(t, 0) / n
            for t, n in self.by_type_total.items()
            if n
        }


def bucket_start(ts: datetime) -> datetime:
    epoch = int(ts.timestamp()) // WINDOW_SECONDS * WINDOW_SECONDS
    return datetime.fromtimestamp(epoch, tz=timezone.utc)


def aggregate(events: Iterable[TaskEvent]) -> Dict[datetime, WindowStats]:
    windows: Dict[datetime, WindowStats] = {}
    for ev in events:
        key = bucket_start(ev.ts)
        w = windows.setdefault(key, WindowStats(start=key))
        w.volume += 1
        if ev.latency_ms is not None:
            w.latencies.append(ev.latency_ms)
        w.by_type_total[ev.task_type] += 1
        if ev.failed:
            w.by_type_failed[ev.task_type] += 1
    return windows


# --------------------------------------------------------------------------
# baseline + z-scores
# --------------------------------------------------------------------------


def _mean_std(values: List[float]) -> Tuple[Optional[float], Optional[float]]:
    if len(values) < 2:
        return (statistics.fmean(values) if values else None), None
    return statistics.fmean(values), statistics.pstdev(values)


def zscore(value: float, mean: Optional[float], std: Optional[float]) -> Optional[float]:
    if mean is None or std is None or std == 0:
        return None
    return (value - mean) / std


def baseline_series(
    windows: Dict[datetime, WindowStats], cutoff: datetime
) -> Dict[str, List[float]]:
    """Trailing per-window series used to build the 7-day baseline."""
    series: Dict[str, List[float]] = {
        METRIC_VOLUME: [],
        METRIC_LATENCY: [],
        "failure_rate": [],
    }
    per_type: Dict[str, List