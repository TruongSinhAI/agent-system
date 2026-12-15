"""perf dashboard widget.

Tracks the four metric families the current report lacks:

  1. p50 / p95 latency per task category
  2. token cost per task and total daily spend
  3. retry / attempt count per task
  4. verified_success_rate alongside raw success_rate

Every metric is rendered with a 7-day sparkline, and a regression alert block
fires when p95 latency or cost-per-task rises more than 25% over the trailing
7-day mean.

Usage:
    perf --json                 # machine-readable payload for scripting
    perf --window 7             # explicit trailing window (days)
    perf --alert-threshold 0.25 # regression threshold (default 0.25)
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

SPARKLINE_RAMP = " .:-=+*#%@"
SPARK_WIDTH = 7
ALERT_THRESHOLD = 0.25
WINDOW_DAYS = 7


# --------------------------------------------------------------------------- #
# record model
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class TaskRecord:
    """A single completed task execution."""

    task_id: str
    category: str
    day: date
    latency_ms: float
    tokens_in: int
    tokens_out: int
    attempts: int
    verified_success: bool
    price_in_per_1k: float = 0.003
    price_out_per_1k: float = 0.015

    @property
    def cost(self) -> float:
        return (
            self.tokens_in / 1000.0 * self.price_in_per_1k
            + self.tokens_out / 1000.0 * self.price_out_per_1k
        )

    @property
    def raw_success(self) -> bool:
        return self.attempts >= 1 and self.latency_ms > 0


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def percentile(values: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile; returns 0.0 for an empty sequence."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, int(round((pct / 100.0) * len(ordered))) - 1))
    return float(ordered[rank])


def sparkline(values: Sequence[float]) -> str:
    """Render a compact 7-char sparkline, right-padded when short."""
    if not values:
        return " " * SPARK_WIDTH
    lo, hi = min(values), max(values)
    span = hi - lo
    cells = []
    for v in values:
        if span <= 0:
            idx = len(SPARKLINE_RAMP) // 2
        else:
            idx = int(((v - lo) / span) * (len(SPARKLINE_RAMP) - 1))
        cells.append(SPARKLINE_RAMP[idx])
    out = "".join(cells)
    return out.ljust(SPARK_WIDTH)


def trailing_mean(values: Sequence[float]) -> float:
    return statistics.fmean(values) if values else 0.0


def pct_change(current: float, baseline: float) -> Optional[float]:
    if baseline <= 0:
        return None
    return (current - baseline) / baseline


# --------------------------------------------------------------------------- #
# aggregation
# --------------------------------------------------------------------------- #
@dataclass
class CategoryStats:
    category: str
    p50_latency_ms: float = 0.0
    p95_latency_ms: float = 0.0
    cost_per_task: float = 0.0
    attempts_per_task: float = 0.0
    retries_per_task: float = 0.0
    raw_success_rate: float = 0.0
    verified_success_rate: float = 0.0
    n: int = 0


@dataclass
class DailyStats:
    day: date
    total_spend: float = 0.0
    n: int = 0


@dataclass
class Alert:
    metric: str
    scope: str
    current: float
    baseline: float
    change: float
    threshold: float

    def as_dict(self) -> Dict[str, object]:
        return {
            "metric": self.metric,
            "scope": self.scope,
            "current": round(self.current, 6),
            "trailing_7d_mean": round(self.baseline, 6),
            "change_pct": round(self.change * 100, 2),
            "threshold_pct": round(self.threshold * 100, 2),
            "message": (
                f"{self.metric} {self.scope} at {self.current:.2f} is "
                f"{self.change * 100:+.1f}% over trailing 7d mean "
                f"{self.baseline:.2f} (threshold {self.threshold * 100:.0f}%)"
            ),
        }


@dataclass
class PerfSnapshot:
    window_days: int
    categories: Dict[str, CategoryStats] = field(default_factory=dict)
    daily: Dict[date, DailyStats] = field(default_factory=dict)
    alerts: List[Alert] = field(default_factory=list)


def aggregate(
    records: Iterable[TaskRecord],
    window_days: int = WINDOW_DAYS,
    alert_threshold: float = ALERT_THRESHOLD,
) -> PerfSnapshot:
    snap = PerfSnapshot(window_days=window_days)
    by_cat: Dict[str, List[TaskRecord]] = {}
    by_day: Dict[date, List[TaskRecord]] = {}

    for r in records:
        by_cat.setdefault(r.category, []).append(r)
        by_day.setdefault(r.day, []).append(r)

    for cat, rows in by_cat.items():
        st = CategoryStats(category=cat, n=len(rows))
        st.p50_latency_ms = percentile([r.latency_ms for r in rows], 50)
        st.p95_latency_ms = percentile([r.latency_ms for r in rows], 95)
        st.cost_per_task = trailing_mean([r.cost for r in rows])
        st.attempts_per_task = trailing_mean([float(r.attempts) for r in rows])
        st.retries_per_task = max(0.0, st.attempts_per_task - 1.0)
        st.raw_success_rate = sum(1 for r in rows if r.raw_success) / len(rows)
        st.verified_success_rate = sum(1 for r in rows if r.verified_success) / len(rows)
        snap.categories[cat] = st

    for day, rows in by_day.items():
        snap.daily[day] = DailyStats(day=day, total_spend=sum(r.cost for r in rows), n=len(rows))

    snap.alerts = _regression_alerts(by_cat, alert_threshold)
    return snap


def _regression_alerts(
    by_cat: Mapping[str, Sequence[TaskRecord]], threshold: float
) -> List[Alert]:
    """Fire when p95 latency or cost-per-task exceeds the trailing 7d mean by >25%."""
    alerts: List[Alert] = []
    for cat, rows in by_cat.items():
        p95_series = _daily_series(rows, lambda r: percentile([x.latency_ms for x in r], 95))
        cost_series = _daily_series(rows, lambda r: trailing_mean([x.cost for x in r]))

        for metric, series, current in (
            ("p95_latency_ms", p95_series, p95_series[-1] if p95_series else 0.0),
            ("cost_per_task", cost_series, cost_series[-1] if cost_series else 0.0),
        ):
            baseline = trailing_mean(series[:-1]) if len(series) > 1 else 0.0
            change = pct_change(current, baseline