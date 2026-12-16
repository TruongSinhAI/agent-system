```python
"""kb dashboard — 4-panel terminal dashboard for the knowledge base.

Panels
------
1. Throughput        tasks/day sparkline for the trailing 14 days
2. Latency / Quality near-miss rate trend + p50/p90 task latency
3. KB Growth         entries added, total entries, top 5 by hits,
                     retrieval hit rate (% of tasks with a followed KB entry)
4. Stale Knowledge   entries with last_used older than 30 days,
                     flagged for review or pruning

Flags
-----
--json         machine-readable output for piping into existing reporting
--watch N      live refresh every N seconds
--days N       throughput window (default 14)
--stale-days N staleness threshold (default 30)
--width N      panel width (default 78)
--no-color     disable ANSI styling

Exit codes
----------
0  healthy
1  retrieval hit rate < 20%  OR  stale entries > 30% of KB
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# thresholds
# --------------------------------------------------------------------------

HIT_RATE_FLOOR = 20.0          # percent
STALE_RATIO_CEILING = 30.0     # percent
DEFAULT_WINDOW_DAYS = 14
DEFAULT_STALE_DAYS = 30
DEFAULT_WIDTH = 78

SPARK_BLOCKS = " .:-=+*#%@"


# --------------------------------------------------------------------------
# styling helpers
# --------------------------------------------------------------------------

class Style:
    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled and sys.stdout.isatty() and os.environ.get("NO_COLOR") is None

    def _wrap(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.enabled else text

    def bold(self, t: str) -> str:
        return self._wrap("1", t)

    def dim(self, t: str) -> str:
        return self._wrap("2", t)

    def red(self, t: str) -> str:
        return self._wrap("31", t)

    def green(self, t: str) -> str:
        return self._wrap("32", t)

    def yellow(self, t: str) -> str:
        return self._wrap("33", t)

    def cyan(self, t: str) -> str:
        return self._wrap("36", t)

    def magenta(self, t: str) -> str:
        return self._wrap("35", t)


# --------------------------------------------------------------------------
# data model
# --------------------------------------------------------------------------

@dataclass
class KBEntry:
    key: str
    hits: int = 0
    last_used: Optional[datetime] = None
    added: Optional[datetime] = None
    status: str = "active"          # active | review | prune

    def age_days(self, now: datetime) -> Optional[float]:
        if self.last_used is None:
            return None
        return (now - self.last_used).total_seconds() / 86400.0


@dataclass
class TaskRecord:
    ts: datetime
    latency_s: float
    near_miss: bool = False
    kb_followed: bool = False


@dataclass
class Snapshot:
    now: datetime
    tasks: List[TaskRecord] = field(default_factory=list)
    entries: List[KBEntry] = field(default_factory=list)


# --------------------------------------------------------------------------
# metrics
# --------------------------------------------------------------------------

def _day(ts: datetime) -> date:
    return ts.astimezone(timezone.utc).date()


def throughput_series(tasks: Sequence[TaskRecord], now: datetime, days: int) -> List[int]:
    counts = {0: 0}
    for i in range(days):
        counts[-i] = 0
    for t in tasks:
        delta = (now.date() - _day(t.ts)).days
        if 0 <= delta < days:
            counts[-delta] += 1
    return [counts[-i] for i in range(days - 1, -1, -1)]


def near_miss_series(tasks: Sequence[TaskRecord], now: datetime, days: int) -> List[float]:
    buckets: Dict[date, List[bool]] = {}
    for t in tasks:
        buckets.setdefault(_day(t.ts), []).append(t.near_miss)
    out: List[float] = []
    for i in range(days - 1, -1, -1):
        d = now.date() - timedelta(days=i)
        vals = buckets.get(d)
        out.append(100.0 * sum(vals) / len(vals) if vals else 0.0)
    return out


def latency_percentiles(tasks: Sequence[TaskRecord]) -> Tuple[float, float]:
    lat = sorted(t.latency_s for t in tasks)
    if not lat:
        return 0.0, 0.0
    p50 = statistics.median(lat)
    idx = min(len(lat) - 1, int(round(0.9 * (len(lat) - 1))))
    return float(p50), float(lat[idx])


def retrieval_hit_rate(tasks: Sequence[TaskRecord]) -> float:
    if not tasks:
        return 0.0
    return 100.0 * sum(1 for t in tasks if t.kb_followed) / len(tasks)


def top_entries(entries: Sequence[KBEntry], n: int = 5) -> List[KBEntry]:
    return sorted(entries, key=lambda e: (-e.hits, e.key))[:n]


def stale_entries(entries: Sequence[KBEntry], now: datetime, days: int) -> List[KBEntry]:
    out = []
    for e in entries:
        age = e.age_days(now)
        if age is not None and age > days:
            out.append(e)
    return sorted(out, key=lambda e: -(e.age_days(now) or 0.0))


def flag_for(e: KBEntry, stale_days: int) -> str:
    age = e.age_days(datetime.now(timezone.utc)) or 0.0
    if age > 3 * stale_days:
        return "prune"
    return "review"


def build_metrics(snap: Snapshot, days: int = DEFAULT_WINDOW_DAYS,
                  stale_days: int = DEFAULT_STALE_DAYS) -> Dict[str, Any]:
    tp = throughput_series(snap.tasks, snap.now, days)
    nm = near_miss_series(snap.tasks, snap.now, days)
    p50, p90 = latency_percentiles(snap.tasks)
    hit = retrieval_hit_rate(snap.tasks)
    stale = stale_entries(snap.entries, snap.now, stale_days)
    total = len(snap.entries)
    stale_ratio = 100.0 * len(stale) / total if total else 0.0
    added_14d = sum(
        1 for e in snap.entries
        if e.added and (snap.now - e.added).total_seconds() <= days * 86400
    )
    return {
        "window_days": days,
        "stale_days": stale_days,
        "throughput": tp,
        "throughput_total": sum(tp),
        "near_miss_trend": nm,
        "near_miss_rate": (sum(nm) / len(nm)) if nm else 0.0,
        "p50_latency_s": round(p50, 3),
        "p90_latency_s": round(p90, 3),
        "kb": {
            "total_entries": total,
            "added_recent": added_14d,
            "top": [{"key": e.key, "hits": e.hits} for e in top_entries(snap.entries)],
            "retrieval_hit_rate": round(hit, 2),
        },
        "stale": {
            "count": len(stale),
            "ratio_pct": round(stale_ratio, 2),