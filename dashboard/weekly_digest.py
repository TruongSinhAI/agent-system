```python
#!/usr/bin/env python3
"""
digest — 7-day rollup command + dashboard widget.

Aggregates the last 7 days of task telemetry into:
  * tasks by type
  * success vs soft-failure counts
  * p50 / p90 latency
  * tokens consumed and estimated cost
  * top 5 knowledge promotions
  * top 5 soft-failure causes
  * week-over-week delta for each of the above

Outputs:
  * markdown report  -> reports/digest-YYYY-WW.md
  * one-line trend   -> appended to metrics/trend.csv (deltas computable)
  * terminal         -> prints the top 3 deltas on invocation

Scheduling:
  * `digest --schedule` installs/refreshes a weekly cron entry.
  * `digest --dashboard` renders the same rollup as a dashboard widget block.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import median
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

ROOT = Path(os.environ.get("DIGEST_ROOT", Path.cwd()))
REPORTS_DIR = ROOT / "reports"
METRICS_DIR = ROOT / "metrics"
TREND_CSV = METRICS_DIR / "trend.csv"
EVENTS_DIR = ROOT / "events"

WINDOW_DAYS = 7
TOP_N = 5
COST_PER_1K_TOKENS = float(os.environ.get("DIGEST_COST_PER_1K", 0.002))
CRON_SPEC = "0 7 * * 1"  # Mondays 07:00

TREND_COLUMNS = [
    "week",
    "week_start",
    "tasks_total",
    "tasks_by_type",
    "success",
    "soft_failure",
    "hard_failure",
    "p50_latency_ms",
    "p90_latency_ms",
    "tokens",
    "cost_usd",
    "promotions",
    "soft_failure_causes",
    "delta_tasks_total",
    "delta_success",
    "delta_soft_failure",
    "delta_p50_latency_ms",
    "delta_p90_latency_ms",
    "delta_tokens",
    "delta_cost_usd",
]


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass
class TaskEvent:
    ts: datetime
    task_type: str
    outcome: str  # success | soft_failure | hard_failure
    latency_ms: float
    tokens: int
    promoted: Optional[str] = None
    cause: Optional[str] = None


@dataclass
class Bucket:
    count: int = 0
    latencies: List[float] = field(default_factory=list)
    tokens: int = 0
    causes: Dict[str, int] = field(default_factory=dict)
    promotions: Dict[str, int] = field(default_factory=dict)


@dataclass
class Rollup:
    week: str
    week_start: date
    week_end: date
    tasks_total: int = 0
    by_type: Dict[str, int] = field(default_factory=dict)
    success: int = 0
    soft_failure: int = 0
    hard_failure: int = 0
    p50_latency_ms: float = 0.0
    p90_latency_ms: float = 0.0
    tokens: int = 0
    cost_usd: float = 0.0
    promotions: Dict[str, int] = field(default_factory=dict)
    causes: Dict[str, int] = field(default_factory=dict)


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------


def _parse_ts(raw: str) -> datetime:
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    raise ValueError(f"unparseable timestamp: {raw!r}")


def load_events(since: datetime, until: datetime) -> List[TaskEvent]:
    events: List[TaskEvent] = []
    if not EVENTS_DIR.exists():
        return events
    for path in sorted(EVENTS_DIR.glob("*.jsonl")):
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ts = _parse_ts(rec["ts"])
                if not (since <= ts < until):
                    continue
                events.append(
                    TaskEvent(
                        ts=ts,
                        task_type=rec.get("task_type", "unknown"),
                        outcome=rec.get("outcome", "success"),
                        latency_ms=float(rec.get("latency_ms", 0.0)),
                        tokens=int(rec.get("tokens", 0)),
                        promoted=rec.get("promoted"),
                        cause=rec.get("cause"),
                    )
                )
    return events


# --------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------


def _pct(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * frac)


def rollup_window(events: List[TaskEvent], week_start: date) -> Rollup:
    week = f"{week_start.isocalendar()[0]}-W{week_start.isocalendar()[1]:02d}"
    r = Rollup(
        week=week,
        week_start=week_start,
        week_end=week_start + timedelta(days=WINDOW_DAYS - 1),
    )
    all_lat: List[float] = []
    for e in events:
        r.tasks_total += 1
        r.by_type[e.task_type] = r.by_type.get(e.task_type, 0) + 1
        if e.outcome == "success":
            r.success += 1
        elif e.outcome == "soft_failure":
            r.soft_failure += 1
            if e.cause:
                r.causes[e.cause] = r.causes.get(e.cause, 0) + 1
        else:
            r.hard_failure += 1
        all_lat.append(e.latency_ms)
        r.tokens += e.tokens
        if e.promoted:
            r.promotions[e.promoted] = r.promotions.get(e.promoted, 0) + 1
    r.p50_latency_ms = _pct(all_lat, 0.50)
    r.p90_latency_ms = _pct(all_lat, 0.90)
    r.cost_usd = round(r.tokens / 1000.0 * COST_PER_1K_TOKENS, 6)
    return r


def build_rollups(now: Optional[datetime] = None) -> Tuple[Rollup, Rollup]:
    now = now or datetime.now()
    week_start = (now - timedelta(days=WINDOW_DAYS - 1)).date()
    prev_start = week_start - timedelta(days=WINDOW_DAYS)
    cur_events = load_events(
        datetime.combine(week_start, datetime.min.time()),
        datetime.combine(week_start + timedelta(days=WINDOW_DAYS), datetime.min.time()),
    )
    prev_events = load_events(
        datetime.combine(prev_start, datetime.min.time()),
        datetime.combine(week_start, datetime.min.time()),
    )
    return rollup_window(cur_events, week_start), rollup_window(prev_events, prev_start)


# --------------------------------------------------------------------------
# Deltas
# --------------------------------------------------------------------------


def _delta(cur: float, prev: float) -> float:
    return round(cur - prev, 6)


def compute_deltas(cur: Rollup, prev: