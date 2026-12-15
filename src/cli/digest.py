```python
#!/usr/bin/env python3
"""`system digest` — daily compounding report CLI.

Prints (or writes) a daily digest covering:
  * task volume and trend vs. the prior period
  * success rate
  * quality-score p10 / p50 / p95
  * latency p50 / p95
  * token cost per task
  * top 5 task_types by volume
  * a "learned" section: KB entries added/merged today + 3 highest-reuse entries

The report is written to reports/digest-YYYY-MM-DD.md and can be emitted as
JSON with --json for piping.

Usage:
    system digest [--period 1d|7d|30d] [--json] [--out DIR] [--stdout-only]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

REPORT_DIR = os.environ.get("DIGEST_REPORT_DIR", "reports")
PERIODS = ("1d", "7d", "30d")
TOP_TASK_TYPES = 5
TOP_REUSED_KB = 3


# --------------------------------------------------------------------------
# period handling
# --------------------------------------------------------------------------

_PERIOD_DAYS = {"1d": 1, "7d": 7, "30d": 30}


def period_days(period: str) -> int:
    try:
        return _PERIOD_DAYS[period]
    except KeyError:
        raise SystemExit(f"error: --period must be one of {', '.join(PERIODS)} (got {period!r})")


def period_window(period: str, now: datetime) -> tuple[datetime, datetime]:
    """Return (start, end) for the current period and the immediately prior period."""
    days = period_days(period)
    end = now
    start = end - timedelta(days=days)
    prior_start = start - timedelta(days=days)
    return start, end, prior_start


# --------------------------------------------------------------------------
# statistics helpers
# --------------------------------------------------------------------------


def percentile(values: Sequence[float], q: float) -> Optional[float]:
    """Linear-interpolated percentile. q in [0, 100]. Returns None for empty input."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * (q / 100.0)
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return ordered[lo] * (1 - frac) + ordered[hi] * frac


def safe_div(numerator: float, denominator: float) -> Optional[float]:
    return numerator / denominator if denominator else None


def pct_change(current: float, prior: float) -> Optional[float]:
    if not prior:
        return None
    return (current - prior) / prior * 100.0


def fmt_pct(value: Optional[float], digits: int = 1) -> str:
    if value is None:
        return "n/a"
    return f"{value:+.{digits}f}%"


def fmt_num(value: Optional[float], digits: int = 2) -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}"


def fmt_int(value: Optional[int]) -> str:
    if value is None:
        return "n/a"
    return f"{value:,}"


# --------------------------------------------------------------------------
# data model
# --------------------------------------------------------------------------


@dataclass
class TaskRecord:
    task_id: str
    task_type: str
    created_at: datetime
    success: bool
    quality_score: Optional[float] = None
    latency_ms: Optional[float] = None
    tokens: int = 0
    cost: float = 0.0


@dataclass
class KBEntry:
    entry_id: str
    title: str
    created_at: datetime
    merged_at: Optional[datetime] = None
    reuse_count: int = 0


@dataclass
class Digest:
    period: str
    generated_at: datetime
    window_start: datetime
    window_end: datetime
    prior_start: datetime
    volume: int = 0
    prior_volume: int = 0
    volume_trend_pct: Optional[float] = None
    success_rate: Optional[float] = None
    prior_success_rate: Optional[float] = None
    quality_p10: Optional[float] = None
    quality_p50: Optional[float] = None
    quality_p95: Optional[float] = None
    latency_p50: Optional[float] = None
    latency_p95: Optional[float] = None
    tokens_per_task: Optional[float] = None
    cost_per_task: Optional[float] = None
    top_task_types: List[tuple[str, int]] = field(default_factory=list)
    kb_added: List[KBEntry] = field(default_factory=list)
    kb_merged: List[KBEntry] = field(default_factory=list)
    kb_top_reuse: List[KBEntry] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "period": self.period,
            "generated_at": self.generated_at.isoformat(),
            "window": {
                "start": self.window_start.isoformat(),
                "end": self.window_end.isoformat(),
                "prior_start": self.prior_start.isoformat(),
            },
            "volume": {"current": self.volume, "prior": self.prior_volume,
                       "trend_pct": self.volume_trend_pct},
            "success_rate": {"current": self.success_rate, "prior": self.prior_success_rate},
            "quality_score": {"p10": self.quality_p10, "p50": self.quality_p50,
                              "p95": self.quality_p95},
            "latency_ms": {"p50": self.latency_p50, "p95": self.latency_p95},
            "cost": {"tokens_per_task": self.tokens_per_task, "cost_per_task": self.cost_per_task},
            "top_task_types": [{"task_type": t, "count": c} for t, c in self.top_task_types],
            "learned": {
                "kb_added": [e.entry_id for e in self.kb_added],
                "kb_merged": [e.entry_id for e in self.kb_merged],
                "kb_top_reuse": [
                    {"entry_id": e.entry_id, "title": e.title, "reuse_count": e.reuse_count}
                    for e in self.kb_top_reuse
                ],
            },
        }


# --------------------------------------------------------------------------
# data source (swap for a real DB/ORM backing store)
# --------------------------------------------------------------------------


class DigestSource:
    """Reads tasks and KB entries. Override with a real backend."""

    def tasks(self, start: datetime, end: datetime) -> List[TaskRecord]:  # pragma: no cover
        raise NotImplementedError

    def kb_entries(self, start: datetime, end: datetime) -> List[KBEntry]:  # pragma: no cover
        raise NotImplementedError


# --------------------------------------------------------------------------
# digest construction
# --------------------------------------------------------------------------


def build_digest(source: DigestSource, period: str, now: datetime) -> Digest:
    start, end, prior_start = period_window(period, now)

    tasks = source.tasks(start, end)
    prior_tasks = source.tasks(prior_start, start)
    kb = source.kb_entries(start, end)

    qualities = [t.quality_score for t in tasks if t.quality_score is not None]
    latencies = [t.latency_ms for t in tasks if t.latency_ms is not None]
    successes = [t for t in tasks if t.success]
    prior_successes = [t for t in prior_tasks if t.success]

    type_counts: Dict[str, int] = {}
    for t in tasks:
        type_counts[t.task_type] = type_counts.get(t.task_type, 0) + 1

    d = Digest(
        period=period,
        generated_at=now,
        window_start=start,
        window_end=end,
        prior_start=prior_start,
        volume=len(tasks),
        prior_volume=len(prior_tasks),
        volume_trend_pct=pct_change(len(tasks), len(prior_tasks)),
        success_rate=safe_div(len(successes), len