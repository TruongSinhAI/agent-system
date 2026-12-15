```python
"""
Task collector: records per-task telemetry and emits metrics to the backend.

Extends the previous binary success_rate collector with:
  - duration_ms per task
  - p50 / p95 duration aggregates per task_type
  - tool_call_count
  - token_in / token_out
  - retry_count
  - soft_failure flag (retried, or quality_score < 3, or duration > 3x median
    for that task_type)
  - soft_failure_rate in the daily summary
"""

from __future__ import annotations

import statistics
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

QUALITY_SCORE_SOFT_FAIL_THRESHOLD = 3
DURATION_MEDIAN_MULTIPLIER = 3.0
PERCENTILE_P50 = 0.50
PERCENTILE_P95 = 0.95

METRIC_PREFIX = "task_collector"


# ---------------------------------------------------------------------------
# Metrics backend adapter
# ---------------------------------------------------------------------------

class MetricsBackend:
    """Existing metrics backend interface (gauges + counters)."""

    def gauge(self, name: str, value: float, labels: Optional[Dict[str, str]] = None) -> None:
        raise NotImplementedError

    def increment(self, name: str, value: float = 1.0, labels: Optional[Dict[str, str]] = None) -> None:
        raise NotImplementedError


class NoopMetricsBackend(MetricsBackend):
    def gauge(self, name: str, value: float, labels: Optional[Dict[str, str]] = None) -> None:
        return None

    def increment(self, name: str, value: float = 1.0, labels: Optional[Dict[str, str]] = None) -> None:
        return None


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------

@dataclass
class TaskRecord:
    task_id: str
    task_type: str
    success: bool
    duration_ms: float
    tool_call_count: int = 0
    token_in: int = 0
    token_out: int = 0
    retry_count: int = 0
    quality_score: Optional[float] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def retried(self) -> bool:
        return self.retry_count > 0

    @property
    def low_quality(self) -> bool:
        return self.quality_score is not None and self.quality_score < QUALITY_SCORE_SOFT_FAIL_THRESHOLD


@dataclass
class TaskTypeAggregate:
    durations: List[float] = field(default_factory=list)
    tool_calls: List[int] = field(default_factory=list)
    tokens_in: List[int] = field(default_factory=list)
    tokens_out: List[int] = field(default_factory=list)
    retries: List[int] = field(default_factory=list)
    total: int = 0
    successes: int = 0
    soft_failures: int = 0

    @property
    def median_duration_ms(self) -> float:
        return statistics.median(self.durations) if self.durations else 0.0

    @property
    def p50_duration_ms(self) -> float:
        return _percentile(self.durations, PERCENTILE_P50)

    @property
    def p95_duration_ms(self) -> float:
        return _percentile(self.durations, PERCENTILE_P95)

    @property
    def success_rate(self) -> float:
        return (self.successes / self.total) if self.total else 0.0

    @property
    def soft_failure_rate(self) -> float:
        return (self.soft_failures / self.total) if self.total else 0.0

    @property
    def avg_tool_calls(self) -> float:
        return statistics.fmean(self.tool_calls) if self.tool_calls else 0.0

    @property
    def avg_token_in(self) -> float:
        return statistics.fmean(self.tokens_in) if self.tokens_in else 0.0

    @property
    def avg_token_out(self) -> float:
        return statistics.fmean(self.tokens_out) if self.tokens_out else 0.0

    @property
    def avg_retry_count(self) -> float:
        return statistics.fmean(self.retries) if self.retries else 0.0


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _percentile(values: Iterable[float], q: float) -> float:
    vals = sorted(values)
    if not vals:
        return 0.0
    if len(vals) == 1:
        return float(vals[0])
    pos = q * (len(vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(vals) - 1)
    frac = pos - lo
    return float(vals[lo] * (1 - frac) + vals[hi] * frac)


# ---------------------------------------------------------------------------
# Collector
# ---------------------------------------------------------------------------

class TaskCollector:
    """Accumulates per-task telemetry, emits gauges, builds daily summaries."""

    def __init__(self, backend: Optional[MetricsBackend] = None) -> None:
        self.backend: MetricsBackend = backend or NoopMetricsBackend()
        self.records: List[TaskRecord] = []
        self._by_type: Dict[str, TaskTypeAggregate] = defaultdict(TaskTypeAggregate)
        self._soft_failures: List[TaskRecord] = []

    # -- ingestion ---------------------------------------------------------

    def record(self, record: TaskRecord) -> None:
        self.records.append(record)
        agg = self._by_type[record.task_type]
        agg.durations.append(record.duration_ms)
        agg.tool_calls.append(record.tool_call_count)
        agg.tokens_in.append(record.token_in)
        agg.tokens_out.append(record.token_out)
        agg.retries.append(record.retry_count)
        agg.total += 1
        if record.success:
            agg.successes += 1
        if self.is_soft_failure(record, agg):
            agg.soft_failures += 1
            self._soft_failures.append(record)
        self._emit_record_gauges(record)

    def record_many(self, records: Iterable[TaskRecord]) -> None:
        for rec in records:
            self.record(rec)

    # -- soft failure ------------------------------------------------------

    def is_soft_failure(self, record: TaskRecord, agg: Optional[TaskTypeAggregate] = None) -> bool:
        agg = agg or self._by_type.get(record.task_type)
        if record.retried:
            return True
        if record.low_quality:
            return True
        median = agg.median_duration_ms if agg else 0.0
        if median > 0 and record.duration_ms > DURATION_MEDIAN_MULTIPLIER * median:
            return True
        return False

    # -- metric emission ---------------------------------------------------

    def _emit_record_gauges(self, record: TaskRecord) -> None:
        labels = {"task_type": record.task_type}
        self.backend.gauge(f"{METRIC_PREFIX}_duration_ms", record.duration_ms, labels)
        self.backend.gauge(f"{METRIC_PREFIX}_tool_call_count", record.tool_call_count, labels)
        self.backend.gauge(f"{METRIC_PREFIX}_token_in", record.token_in, labels)
        self.backend.gauge(f"{METRIC_PREFIX}_token_out", record.token_out, labels)
        self.backend.gauge(f"{METRIC_PREFIX}_retry_count", record.retry_count, labels)
        self.backend.gauge(
            f"{METRIC_PREFIX}_soft_failure",
            1.0 if self.is_soft_failure(record) else 0.0,
            labels,
        )

    def emit_aggregates(self) -> None:
        """Emit p50/p95 and per-type aggregate gauges."""
        for task_type, agg in self._by_type.items():
            labels = {"task_type": task_type}
            self.backend.gauge(f"{METRIC_PREFIX}_duration_p50_ms", agg.p50_duration_ms, labels)
            self.backend.gauge(f"{METRIC_PREFIX}_duration_p95_ms", agg.p95_duration_ms, labels)
            self.backend.gauge(f"{METRIC_PREFIX}_duration_median_ms", agg.median_duration_ms, labels)
            self.backend.gauge(f"{METRIC_PREFIX}_avg_tool_call_count", agg.avg_tool_calls, labels)
            self.backend.gauge(f"{METRIC_PREFIX}_avg_token_in", agg.avg_token_in, labels)
            self.backend.gauge(f"{METRIC_PREFIX}_avg_token_out", agg.avg_token_out, labels)
            self.backend.gauge(f"{METRIC_PREFIX}_avg_retry_count", agg.avg_retry_count, labels)
            self.backend.gauge(f"{METRIC_PREFIX}_success_rate", agg.success_rate, labels)
            self