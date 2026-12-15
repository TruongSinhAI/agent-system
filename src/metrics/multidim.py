```python
"""Task metrics tracker.

Four-axis tracker replacing the old binary success/failure metric:

  1. success_rate          - per task_type, rolling window
  2. latency_ms p50 / p95  - per task_type
  3. token_cost_per_task   - per task_type (input + output tokens)
  4. retry_count           - per task_type

Outputs
------
* Daily JSONL rollup:  metrics/daily/<YYYY-MM-DD>.jsonl
* Report command:      metrics report --last 7d   (prints a table)

Alerts
-----
* LATENCY_WOW: any task_type whose p95 latency rises > 40% week-over-week,
  raised even when success_rate is 100%.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

METRICS_DIR = Path(os.environ.get("METRICS_DIR", "metrics"))
DAILY_DIR = METRICS_DIR / "daily"
SCHEMA_VERSION = 2

# Alert thresholds
P95_WOW_RISE_PCT = 40.0
P95_WOW_MIN_SAMPLES = 5


# --------------------------------------------------------------------------
# Recording
# --------------------------------------------------------------------------
@dataclass
class TaskResult:
    task_type: str
    success: bool
    latency_ms: float
    tokens_in: int = 0
    tokens_out: int = 0
    retries: int = 0
    ts: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


def _utc(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def percentile(values: Sequence[float], pct: float) -> Optional[float]:
    """Linear-interpolation percentile; None for empty input."""
    if not values:
        return None
    s = sorted(values)
    if len(s) == 1:
        return float(s[0])
    pos = (len(s) - 1) * (pct / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(s[lo])
    frac = pos - lo
    return float(s[lo] + (s[hi] - s[lo]) * frac)


@dataclass
class Bucket:
    total: int = 0
    successes: int = 0
    latencies: List[float] = field(default_factory=list)
    tokens: int = 0
    retries: int = 0

    def add(self, r: TaskResult) -> None:
        self.total += 1
        self.successes += 1 if r.success else 0
        self.latencies.append(float(r.latency_ms))
        self.tokens += int(r.tokens_in) + int(r.tokens_out)
        self.retries += int(r.retries)

    def rollup(self, task_type: str) -> Dict[str, object]:
        return {
            "task_type": task_type,
            "count": self.total,
            "success_rate": (self.successes / self.total) if self.total else None,
            "latency_ms_p50": percentile(self.latencies, 50),
            "latency_ms_p95": percentile(self.latencies, 95),
            "token_cost_per_task": (self.tokens / self.total) if self.total else None,
            "retry_count": self.retries,
        }


def rollup_day(results: Iterable[TaskResult], day: date) -> Dict[str, object]:
    buckets: Dict[str, Bucket] = defaultdict(Bucket)
    for r in results:
        buckets[r.task_type].add(r)
    return {
        "schema_version": SCHEMA_VERSION,
        "date": day.isoformat(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "tasks": [b.rollup(t) for t in sorted(buckets)],
    }


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------
def daily_path(day: date) -> Path:
    return DAILY_DIR / f"{day.isoformat()}.jsonl"


def write_rollup(rollup: Dict[str, object], day: Optional[date] = None) -> Path:
    day = day or date.fromisoformat(rollup["date"])
    path = daily_path(day)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(rollup, sort_keys=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    return path


def read_rollups(since: date, until: date) -> List[Dict[str, object]]:
    out: List[Dict[str, object]] = []
    d = since
    while d <= until:
        path = daily_path(d)
        if path.exists():
            with path.open(encoding="utf-8") as fh:
                for raw in fh:
                    raw = raw.strip()
                    if raw:
                        out.append(json.loads(raw))
        d += timedelta(days=1)
    return out


# --------------------------------------------------------------------------
# Alerts
# --------------------------------------------------------------------------
@dataclass
class Alert:
    rule: str
    task_type: str
    detail: str

    def __str__(self) -> str:
        return f"[{self.rule}] {self.task_type}: {self.detail}"


def _p95_by_task(rollups: Sequence[Dict[str, object]]) -> Dict[str, float]:
    acc: Dict[str, List[float]] = defaultdict(list)
    for roll in rollups:
        for t in roll.get("tasks", []):
            if t.get("latency_ms_p95") is not None:
                acc[t["task_type"]].append(float(t["latency_ms_p95"]))
    return {k: percentile(v, 50) for k, v in acc.items() if v}


def latency_wow_alerts(
    current: Sequence[Dict[str, object]],
    previous: Sequence[Dict[str, object]],
    threshold_pct: float = P95_WOW_RISE_PCT,
) -> List[Alert]:
    """Flag task_types whose p95 latency rose > threshold_pct week-over-week.

    Raised unconditionally with respect to success_rate: a task_type sitting at
    a 100% success_rate is still alerted on.
    """
    cur = _p95_by_task(current)
    prev = _p95_by_task(previous)
    alerts: List[Alert] = []
    for task_type, cur_p95 in sorted(cur.items()):
        prev_p95 = prev.get(task_type)
        if prev_p95 in (None, 0):
            continue
        rise = (cur_p95 - prev_p95) / prev_p95 * 100.0
        if rise > threshold_pct:
            alerts.append(
                Alert(
                    rule="LATENCY_WOW",
                    task_type=task_type,
                    detail=(
                        f"p95 {prev_p95:.0f}ms -> {cur_p95:.0f}ms "
                        f"(+{rise:.1f}% WoW, threshold +{threshold_pct:.0f}%)"
                    ),
                )
            )
    return alerts


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------
def _fmt(value, spec=".2f", none="—"):
    return none if value is None else format(value, spec)


def render_table(rollups: Sequence[Dict[str, object]], alerts: Sequence[Alert]) -> str:
    header = (
        f"{'task_type':<22}{'n':>7}{'success':>9}{'p50_ms':>9}{'p95_ms':>9}"
        f"{'tok/task':>10}{'retries':>9}"
    )
    lines = [header, "-" * len(header)]
    for roll in rollups:
        for t in roll.get("tasks", []):
            sr = t.get("success_rate")
            lines.append(
                f"{t['task_type']:<22}{t['count']:>7}"
