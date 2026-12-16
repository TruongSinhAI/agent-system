"""health.py -- `status --health` dashboard widget.

Tracks leading indicators that stay informative while success_rate is saturated
at 100.0% and failed_tasks is 0:

  1. task latency          (p50 and p95, milliseconds)
  2. tokens per task       (mean)
  3. tool calls per task   (mean)
  4. retry / near-fail     (tasks that succeeded only after a retry, rate)
  5. human intervention    (rate of tasks that needed a human hand-off)
  6. knowledge-base hits   (rate of tasks that consulted the KB)

Each signal is rendered as a 7-day sparkline. Alerts fire when the current p95
latency exceeds the trailing 7-day median by more than 25%, or when the retry
rate exceeds 5%.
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
LATENCY_ANOMALY_RATIO = 1.25  # p95 > 125% of trailing median -> alert
RETRY_RATE_THRESHOLD = 0.05   # retry rate > 5% -> alert
MIN_DAYS_FOR_ANOMALY = 3      # need a trailing window before flagging


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskRecord:
    day: date
    duration_ms: float
    attempts: int
    tokens: int
    tool_calls: int
    human_intervened: bool
    kb_hit: bool
    success: bool


class TaskStore(Protocol):
    def records(self, since: date) -> Iterable[TaskRecord]: ...


@dataclass
class DayMetrics:
    day: date
    p50_ms: float | None
    p95_ms: float | None
    tokens_mean: float | None
    tool_calls_mean: float | None
    retries: int | None
    retry_rate: float | None
    human_rate: float | None
    kb_hit_rate: float | None
    n: int


@dataclass
class HealthReport:
    days: list[DayMetrics] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)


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


def is_near_fail(rec: TaskRecord) -> bool:
    """Succeeded, but only after at least one retry."""
    return rec.success and rec.attempts > 1


def compute_day_metrics(day: date, recs: Sequence[TaskRecord]) -> DayMetrics:
    if not recs:
        return DayMetrics(day, None, None, None, None, 0, None, None, None, 0)

    durations = [r.duration_ms for r in recs]
    tokens = [float(r.tokens) for r in recs]
    tool_calls = [float(r.tool_calls) for r in recs]
    retries = sum(1 for r in recs if is_near_fail(r))
    humans = sum(1 for r in recs if r.human_intervened)
    kb_hits = sum(1 for r in recs if r.kb_hit)
    n = len(recs)

    return DayMetrics(
        day=day,
        p50_ms=_percentile(durations, 0.50),
        p95_ms=_percentile(durations, 0.95),
        tokens_mean=statistics.fmean(tokens),
        tool_calls_mean=statistics.fmean(tool_calls),
        retries=retries,
        retry_rate=retries / n,
        human_rate=humans / n,
        kb_hit_rate=kb_hits / n,
        n=n,
    )


def build_report(store: TaskStore, today: date) -> HealthReport:
    days = [today - timedelta(days=i) for i in range(SPARKLINE_DAYS)][::-1]
    all_recs = list(store.records(days[0]))
    by_day: dict[date, list[TaskRecord]] = {d: [] for d in days}
    for rec in all_recs:
        if rec.day in by_day:
            by_day[rec.day].append(rec)

    report = HealthReport(days=[compute_day_metrics(d, by_day[d]) for d in days])
    report.alerts = detect_alerts(report.days)
    return report


def detect_alerts(days: Sequence[DayMetrics]) -> list[str]:
    """Flag p95 latency spikes and elevated retry rates."""
    alerts: list[str] = []

    series = [d.p95_ms for d in days if d.p95_ms is not None]
    if len(series) >= MIN_DAYS_FOR_ANOMALY:
        current = series[-1]
        trailing = series[:-1]
        median = statistics.median(trailing)
        if median > 0 and current > median * LATENCY_ANOMALY_RATIO:
            alerts.append(
                f"latency p95: {current:.0f}ms vs 7-day median {median:.0f}ms "
                f"(+{(current / median - 1) * 100:.0f}%)"
            )

    rates = [d.retry_rate for d in days if d.retry_rate is not None]
    if rates and rates[-1] > RETRY_RATE_THRESHOLD:
        alerts.append(
            f"retry rate: {rates[-1] * 100:.1f}% exceeds "
            f"{RETRY_RATE_THRESHOLD * 100:.0f}% threshold"
        )

    return alerts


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

    last = days[-1]
    lines = [
        f"health  (last {len(days)} days, {sum(d.n for d in days)} tasks)",
        "-" * 62,
        f"  latency p50     {sparkline(col(lambda d: d.p50_ms))}  "
        f"now {_fmt(last.p50_ms, '.0f', 'ms')}",
