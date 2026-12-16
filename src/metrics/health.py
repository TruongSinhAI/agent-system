```python
"""health.py -- `status --health` dashboard widget.

Tracks four signals beyond the plain success rate:

  1. task duration          (p50 and p95, milliseconds)
  2. retry count per task   (mean and max, attempts - 1)
  3. cost per task          (USD, mean and p95)
  4. silent failures        (success == True but empty output or zero tool calls)

Each signal is rendered as a 7-day sparkline. An anomaly flag is raised for a
metric when the current p95 exceeds the trailing median p95 by more than 40%.
"""

from __future__ import annotations

import argparse
import statistics
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Iterable, Protocol, Sequence

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

SPARKLINE_DAYS = 7
ANOMALY_RATIO = 1.40  # p95 > 140% of trailing median -> anomaly
MIN_DAYS_FOR_ANOMALY = 3  # need a trailing window before flagging


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskRecord:
    day: date
    duration_ms: float
    attempts: int
    cost_usd: float
    tool_calls: int
    output: str
    success: bool


class TaskStore(Protocol):
    def records(self, since: date) -> Iterable[TaskRecord]: ...


@dataclass
class DayMetrics:
    day: date
    p50_ms: float | None
    p95_ms: float | None
    retries_mean: float | None
    retries_max: int | None
    cost_mean: float | None
    cost_p95: float | None
    silent_failures: int | None
    silent_rate: float | None
    n: int


@dataclass
class HealthReport:
    days: list[DayMetrics] = field(default_factory=list)
    anomalies: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Metric computation
# ---------------------------------------------------------------------------


def _percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * q
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    frac = pos - low
    return ordered[low] * (1 - frac) + ordered[high] * frac


def is_silent_failure(rec: TaskRecord) -> bool:
    """Success reported, but nothing observable happened."""
    if not rec.success:
        return False
    return (not rec.output.strip()) or rec.tool_calls == 0


def compute_day_metrics(day: date, recs: Sequence[TaskRecord]) -> DayMetrics:
    if not recs:
        return DayMetrics(day, None, None, None, None, None, None, 0, None, 0)

    durations = [r.duration_ms for r in recs]
    retries = [max(0, r.attempts - 1) for r in recs]
    costs = [r.cost_usd for r in recs]
    silent = sum(1 for r in recs if is_silent_failure(r))

    return DayMetrics(
        day=day,
        p50_ms=_percentile(durations, 0.50),
        p95_ms=_percentile(durations, 0.95),
        retries_mean=statistics.fmean(retries),
        retries_max=max(retries),
        cost_mean=statistics.fmean(costs),
        cost_p95=_percentile(costs, 0.95),
        silent_failures=silent,
        silent_rate=silent / len(recs),
        n=len(recs),
    )


def build_report(store: TaskStore, today: date) -> HealthReport:
    days = [today - timedelta(days=i) for i in range(SPARKLINE_DAYS)][::-1]
    all_recs = list(store.records(days[0]))
    by_day: dict[date, list[TaskRecord]] = {d: [] for d in days}
    for rec in all_recs:
        if rec.day in by_day:
            by_day[rec.day].append(rec)

    report = HealthReport(days=[compute_day_metrics(d, by_day[d]) for d in days])
    report.anomalies = detect_anomalies(report.days)
    return report


def detect_anomalies(days: Sequence[DayMetrics]) -> list[str]:
    """Flag metrics whose p95 rose >40% over the trailing median."""
    flags: list[str] = []
    for metric, getter in (
        ("duration p95", lambda d: d.p95_ms),
        ("cost p95", lambda d: d.cost_p95),
    ):
        series = [v for v in (getter(d) for d in days) if v is not None]
        if len(series) < MIN_DAYS_FOR_ANOMALY:
            continue
        current = series[-1]
        trailing = series[:-1]
        median = statistics.median(trailing)
        if median > 0 and current > median * ANOMALY_RATIO:
            flags.append(
                f"{metric}: {current:.2f} vs trailing median {median:.2f} "
                f"(+{(current / median - 1) * 100:.0f}%)"
            )
    return flags


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

SPARK = " .:-=+*#%@"


def sparkline(values: Sequence[float | None]) -> str:
    clean = [0.0 if v is None else float(v) for v in values]
    if not clean:
        return ""
    lo, hi = min(clean), max(clean)
    if hi == lo:
        return SPARK[len(SPARK) // 2] * len(clean)
    span = hi - lo
    return "".join(SPARK[int((v - lo) / span * (len(SPARK) - 1))] for v in clean)


def _fmt(value: float | None, spec: str, suffix: str = "") -> str:
    return "n/a" if value is None else f"{format(value, spec)}{suffix}"


def render(report: HealthReport) -> str:
    days = report.days
    if not days:
        return "health: no data in the last 7 days"

    def col(getter):
        return [getter(d) for d in days]

    lines = [
        f"health  (last {len(days)} days, {sum(d.n for d in days)} tasks)",
        "-" * 62,
        f"  duration p50   {sparkline(col(lambda d: d.p50_ms))}  "
        f"now {_fmt(days[-1].p50_ms, '.0f', 'ms')}",
        f"  duration p95   {sparkline(col(lambda d: d.p95_ms))}  "
        f"now {_fmt(days[-1].p95_ms, '.0f', 'ms')}",
        f"  retries/task   {sparkline(col(lambda d: d.retries_mean))}  "
        f"now {_fmt(days[-1].retries_mean, '.2f')} (max {days[-1].retries_max})",
        f"  cost/task      {sparkline(col(lambda d: d.cost_mean))}  "
        f"now {_fmt(days[-1].cost_mean, '$.4f')} (p95 {_fmt(days[-1].cost_p95, '$.4f')})",
        f"  silent fails   {sparkline([float(d.silent_failures or 0) for d in days])}  "
        f"now {days[-1].silent_failures} "
        f"({_fmt(days[-1].silent_rate, '.1%', '') if days[-1].silent_rate is not None else 'n/a'})",
    ]

    if report.anomalies:
        lines.append("")
        lines.append("  ! ANOMALY")
        lines.extend(f"    - {a}" for a in report.anomalies)
    else:
        lines.append("")
        lines.append(f" 