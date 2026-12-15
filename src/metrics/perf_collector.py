"""
Metrics collector, perf reporting, and latency alerting.

Extends the previous pass/fail-only collector to record, per task:
  * p50 / p95 latency
  * token cost (prompt + completion, summed)
  * tool-call count
  * retry count

Exposes:
  * `status --perf` CLI flag
  * a dashboard widget rendering a 7-day trend sparkline per task_type
  * an alert rule: warn when p95 latency for any task_type rises >30%
    above its 7-day baseline, even if success rate stays at 100%.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

P95_BASELINE_DAYS = 7
P95_RISE_THRESHOLD = 0.30          # >30% above baseline -> warn
SPARKLINE_BUCKETS = 7              # one bucket per day for the widget
SPARKLINE_GLYPHS = " .:-=+*#%@"

# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------


@dataclass
class TaskRecord:
    """A single observed task execution."""

    task_type: str
    task_id: str
    ts: float
    latency_s: float
    tokens_in: int = 0
    tokens_out: int = 0
    tool_calls: int = 0
    retries: int = 0
    ok: bool = True

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out


@dataclass
class TaskTypeStats:
    """Aggregated stats for one task_type over a window."""

    task_type: str
    count: int = 0
    latencies: List[float] = field(default_factory=list)
    tokens: int = 0
    tool_calls: int = 0
    retries: int = 0
    failures: int = 0

    def add(self, rec: TaskRecord) -> None:
        self.count += 1
        self.latencies.append(rec.latency_s)
        self.tokens += rec.tokens
        self.tool_calls += rec.tool_calls
        self.retries += rec.retries
        if not rec.ok:
            self.failures += 1

    # -- percentiles ---------------------------------------------------
    def p50(self) -> float:
        return _percentile(self.latencies, 50)

    def p95(self) -> float:
        return _percentile(self.latencies, 95)

    # -- derived rates --------------------------------------------------
    @property
    def success_rate(self) -> float:
        if self.count == 0:
            return 0.0
        return (self.count - self.failures) / self.count

    @property
    def avg_tokens(self) -> float:
        return self.tokens / self.count if self.count else 0.0

    @property
    def avg_tool_calls(self) -> float:
        return self.tool_calls / self.count if self.count else 0.0

    @property
    def avg_retries(self) -> float:
        return self.retries / self.count if self.count else 0.0


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    k = (len(ordered) - 1) * (pct / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(ordered) - 1)
    frac = k - lo
    return ordered[lo] * (1 - frac) + ordered[hi] * frac


# --------------------------------------------------------------------------
# Collector
# --------------------------------------------------------------------------


class MetricsCollector:
    """In-memory collector with a rolling 7-day window."""

    def __init__(self, window_days: int = P95_BASELINE_DAYS) -> None:
        self.window_days = window_days
        self._records: List[TaskRecord] = []

    # -- ingestion ------------------------------------------------------
    def record(self, rec: TaskRecord) -> None:
        self._records.append(rec)
        self._prune()

    def record_many(self, recs: Iterable[TaskRecord]) -> None:
        for rec in recs:
            self.record(rec)

    def _prune(self) -> None:
        cutoff = time.time() - self.window_days * 86400
        self._records = [r for r in self._records if r.ts >= cutoff]

    # -- queries --------------------------------------------------------
    def window_records(self, task_type: Optional[str] = None) -> List[TaskRecord]:
        self._prune()
        if task_type is None:
            return list(self._records)
        return [r for r in self._records if r.task_type == task_type]

    def stats(self, task_type: Optional[str] = None) -> Dict[str, TaskTypeStats]:
        grouped: Dict[str, TaskTypeStats] = defaultdict(
            lambda: TaskTypeStats(task_type=task_type or "all")
        )
        for rec in self.window_records(task_type):
            grouped[rec.task_type].add(rec)
        return dict(grouped)

    def baseline_p95(self, task_type: str) -> float:
        """p95 over the full 7-day window, used as the alert baseline."""
        return _percentile([r.latency_s for r in self.window_records(task_type)], 95)

    # -- sparkline ------------------------------------------------------
    def daily_p95_series(self, task_type: str, days: int = SPARKLINE_BUCKETS) -> List[float]:
        """One p95 value per day, oldest first; 0.0 for empty days."""
        now = datetime.now(timezone.utc)
        series: List[float] = []
        for i in range(days - 1, -1, -1):
            day_end = now - timedelta(days=i)
            day_start = day_end - timedelta(days=1)
            vals = [
                r.latency_s
                for r in self.window_records(task_type)
                if day_start.timestamp() <= r.ts < day_end.timestamp()
            ]
            series.append(_percentile(vals, 95))
        return series

    def sparkline(self, task_type: str) -> str:
        series = self.daily_p95_series(task_type)
        peak = max(series) if series else 0.0
        if peak <= 0:
            return SPARKLINE_GLYPHS[0] * len(series)
        out = []
        for v in series:
            idx = int(round((v / peak) * (len(SPARKLINE_GLYPHS) - 1)))
            out.append(SPARKLINE_GLYPHS[idx])
        return "".join(out)


# --------------------------------------------------------------------------
# Alert rule
# --------------------------------------------------------------------------


@dataclass
class PerfAlert:
    task_type: str
    p95_s: float
    baseline_p95_s: float
    rise_pct: float
    success_rate: float
    message: str


def check_p95_alerts(
    collector: MetricsCollector,
    threshold: float = P95_RISE_THRESHOLD,
) -> List[PerfAlert]:
    """
    Warn when p95 latency for any task_type rises >`threshold` above its
    7-day baseline, even if success rate stays at 100%.

    The baseline is the p95 of the oldest 3 days of the window; the current
    value is the p95 of the most recent 3 days. Success rate is reported but
    deliberately not part of the trigger condition.
    """
    alerts: List[PerfAlert] = []
    now = time.time()
    mid = now - (collector.window_days / 2.0) * 86400

    for task_type in {r.task_type for r in collector.window_records()}:
        recs = collector.window_records(task_type)
        older = [r.latency_s for r in recs if r.ts < mid]
        newer = [r.latency_s for r in recs if r.ts >= mid]
        if not older or not newer:
            continue

        baseline = _percentile(older, 95)
        current = _percentile(newer, 95)
        if baseline <= 0:
            continue

