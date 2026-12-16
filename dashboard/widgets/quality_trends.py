"""Non-binary quality dashboard widget.

Tracks four saturation-resistant metrics per day and renders:

  * a 7-day sparkline row (one line per metric), and
  * a "regressions" table listing every day whose p95 task duration rose
    more than 25% over the trailing median.

Metrics tracked per task:
  1. duration_ms          -> p50 / p95 duration
  2. cost                 -> total token or API cost per task
  3. retries              -> retry count for tasks that eventually succeeded
  4. conformance          -> output-length / schema-conformance score in [0, 1]
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

SPARK_CHARS = " .:-=+*#%@"
WINDOW_DAYS = 7
REGRESSION_THRESHOLD = 0.25  # p95 up >25% over trailing median


# --------------------------------------------------------------------------
# Metric record
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskMetric:
    """A single completed task's observation."""

    duration_ms: float
    cost: float
    retries: int
    conformance: float


@dataclass
class DayBucket:
    """Aggregated observations for one calendar day."""

    day: date
    durations: List[float] = field(default_factory=list)
    costs: List[float] = field(default_factory=list)
    retries: List[int] = field(default_factory=list)
    conformance: List[float] = field(default_factory=list)

    def record(self, metric: TaskMetric) -> None:
        self.durations.append(metric.duration_ms)
        self.costs.append(metric.cost)
        self.retries.append(metric.retries)
        self.conformance.append(metric.conformance)

    # -- per-metric summaries ------------------------------------------------

    def p50_duration(self) -> Optional[float]:
        return _percentile(self.durations, 50)

    def p95_duration(self) -> Optional[float]:
        return _percentile(self.durations, 95)

    def mean_cost(self) -> Optional[float]:
        return _mean(self.costs)

    def mean_retries(self) -> Optional[float]:
        return _mean([float(r) for r in self.retries])

    def mean_conformance(self) -> Optional[float]:
        return _mean(self.conformance)

    def task_count(self) -> int:
        return len(self.durations)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _mean(values: Sequence[float]) -> Optional[float]:
    return statistics.fmean(values) if values else None


def _percentile(values: Sequence[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    frac = rank - low
    return ordered[low] * (1 - frac) + ordered[high] * frac


def _median(values: Sequence[float]) -> Optional[float]:
    return statistics.median(values) if values else None


def _spark(values: Sequence[Optional[float]], width: int) -> str:
    """Render one sparkline row, padding missing days with spaces."""
    present = [v for v in values if v is not None]
    if not present:
        return " " * width
    lo, hi = min(present), max(present)
    span = hi - lo if hi > lo else 1.0
    cells: List[str] = []
    for v in values:
        if v is None:
            cells.append(" ")
            continue
        idx = int(((v - lo) / span) * (len(SPARK_CHARS) - 1))
        cells.append(SPARK_CHARS[max(0, min(len(SPARK_CHARS) - 1, idx))])
    return "".join(cells)


def _fmt(value: Optional[float], suffix: str = "") -> str:
    if value is None:
        return "—"
    if abs(value) >= 1000:
        return f"{value:,.0f}{suffix}"
    if abs(value) >= 10:
        return f"{value:.1f}{suffix}"
    return f"{value:.3f}{suffix}"


# --------------------------------------------------------------------------
# Dashboard
# --------------------------------------------------------------------------


class QualityDashboard:
    """Rolling window dashboard over daily non-binary quality metrics."""

    def __init__(
        self,
        window_days: int = WINDOW_DAYS,
        regression_threshold: float = REGRESSION_THRESHOLD,
    ) -> None:
        self.window_days = window_days
        self.regression_threshold = regression_threshold
        self._days: Dict[date, DayBucket] = {}

    # -- ingestion -----------------------------------------------------------

    def record(self, metric: TaskMetric, day: Optional[date] = None) -> None:
        bucket = self._days.setdefault(day or date.today(), DayBucket(day=day or date.today()))
        bucket.record(metric)

    def record_many(
        self, metrics: Iterable[TaskMetric], day: Optional[date] = None
    ) -> None:
        for m in metrics:
            self.record(m, day=day)

    # -- window --------------------------------------------------------------

    def window(self, end: Optional[date] = None) -> List[DayBucket]:
        end = end or date.today()
        start = end - timedelta(days=self.window_days - 1)
        return [self._days[d] for d in (start + timedelta(days=i) for i in range(self.window_days))
                if d in self._days]

    # -- sparkline row -------------------------------------------------------

    def sparkline_row(self, end: Optional[date] = None) -> str:
        buckets = self.window(end)
        days = [b.day for b in buckets]
        pad = self.window_days - len(buckets)
        lead, trail = " " * pad, " " * (self.window_days - pad - len(days))

        def row(label: str, values: List[Optional[float]]) -> str:
            return f"{label:<14}{_spark(values, self.window_days)}\n"

        lines = [
            row("p50 dur", [b.p50_duration() for b in buckets]),
            row("p95 dur", [b.p95_duration() for b in buckets]),
            row("cost/task", [b.mean_cost() for b in buckets]),
            row("retries", [b.mean_retries() for b in buckets]),
            row("conform", [b.mean_conformance() for b in buckets]),
        ]
        header = f"{'':<14}{''.join(str(d.day) for d in days)}\n"
        return header + "".join(lines) + f"{'':<14}{trail}"

    # -- regressions ---------------------------------------------------------

    def regressions(self, end: Optional[date] = None) -> List[Tuple[date, float, float, float]]:
        """Days whose p95 duration exceeded trailing median by > threshold.

        The trailing median is computed over up to `window_days` prior days
        (excluding the day under test). Returns (day, p95, trailing_median,
        pct_change).
        """
        buckets = self.window(end)
        out: List[Tuple[date, float, float, float]] = []
        for i, bucket in enumerate(buckets):
            p95 = bucket.p95_duration()
            if p95 is None:
                continue
            prior = [b.p95_duration() for b in buckets[max(0, i - self.window_days):i]]
            prior = [p for p in prior if p is not None]
            if not prior:
                continue
            base = _median(prior)
            if base is None or base <= 0:
                continue
            change = (p95 - base) / base
            if change > self.regression_threshold:
                out.append((bucket.day, p95, base, change))
        return out

    def regressions_table(self, end: Optional[date] = None) -> str:
        rows = self.regressions(end)
        head = (
            f"{'day':<12}