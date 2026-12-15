"""system health — daily operational digest for the task engine.

Adds a `system health` CLI command that prints a daily digest of:

  * task volume vs. 7-day / 30-day moving averages
  * success rate
  * verification coverage
  * p50 / p95 task duration
  * retry rate
  * tool-error rate
  * knowledge base growth (entries added / retrieved)

Usage:

    python -m system_health health
    python -m system_health health --json
    python -m system_health health --watch --interval 300
    python -m system_health health --date 2024-05-01 --window 30
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence

# --------------------------------------------------------------------------- #
# Thresholds
# --------------------------------------------------------------------------- #

VOLUME_DROP_THRESHOLD = 0.40   # alert when volume is >40% below baseline
P95_SPIKE_MULTIPLIER = 2.0     # alert when p95 duration rises >2x baseline


class ThresholdExceeded(Exception):
    """Raised by --watch mode when an alert condition fires."""

    def __init__(self, alerts: Sequence["Alert"]):
        self.alerts = list(alerts)
        super().__init__("; ".join(a.message for a in self.alerts))


# --------------------------------------------------------------------------- #
# Domain records
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class TaskRecord:
    id: str
    started_at: datetime
    finished_at: Optional[datetime] = None
    status: str = "completed"          # completed | failed | running | cancelled
    verified: Optional[bool] = None    # None => verification not applicable
    retries: int = 0
    tool_calls: int = 0
    tool_errors: int = 0

    @property
    def day(self) -> date:
        return self.started_at.astimezone(timezone.utc).date()

    @property
    def duration(self) -> Optional[float]:
        if self.finished_at is None:
            return None
        return (self.finished_at - self.started_at).total_seconds()


@dataclass(frozen=True)
class KbEvent:
    kind: str                          # "added" | "retrieved"
    at: datetime
    count: int = 1


# --------------------------------------------------------------------------- #
# Storage protocol
# --------------------------------------------------------------------------- #

class HealthStore(Protocol):
    """Minimal surface a backing store must expose for `system health`."""

    def tasks_between(self, start: datetime, end: datetime) -> Iterable[TaskRecord]:
        ...

    def kb_events_between(self, start: datetime, end: datetime) -> Iterable[KbEvent]:
        ...


# --------------------------------------------------------------------------- #
# Metrics
# --------------------------------------------------------------------------- #

@dataclass
class DayMetrics:
    day: date
    volume: int = 0
    succeeded: int = 0
    failed: int = 0
    verified: int = 0
    verifiable: int = 0
    durations: List[float] = field(default_factory=list)
    retried: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    kb_added: int = 0
    kb_retrieved: int = 0

    # -- derived ---------------------------------------------------------- #

    @property
    def success_rate(self) -> Optional[float]:
        done = self.succeeded + self.failed
        return self.succeeded / done if done else None

    @property
    def verification_coverage(self) -> Optional[float]:
        return self.verified / self.verifiable if self.verifiable else None

    @property
    def retry_rate(self) -> Optional[float]:
        return self.retried / self.volume if self.volume else None

    @property
    def tool_error_rate(self) -> Optional[float]:
        return self.tool_errors / self.tool_calls if self.tool_calls else None

    @staticmethod
    def _pct(values: Sequence[float], q: float) -> Optional[float]:
        if not values:
            return None
        ordered = sorted(values)
        if len(ordered) == 1:
            return ordered[0]
        pos = (len(ordered) - 1) * q
        low = int(pos)
        high = min(low + 1, len(ordered) - 1)
        frac = pos - low
        return ordered[low] * (1 - frac) + ordered[high] * frac

    @property
    def p50_duration(self) -> Optional[float]:
        return self._pct(self.durations, 0.50)

    @property
    def p95_duration(self) -> Optional[float]:
        return self._pct(self.durations, 0.95)

    @property
    def mean_duration(self) -> Optional[float]:
        return statistics.fmean(self.durations) if self.durations else None

    def to_dict(self) -> Dict[str, Any]:
        def r(value, nd=4):
            return None if value is None else round(value, nd)

        return {
            "date": self.day.isoformat(),
            "volume": self.volume,
            "success_rate": r(self.success_rate),
            "verification_coverage": r(self.verification_coverage),
            "p50_duration_s": r(self.p50_duration, 3),
            "p95_duration_s": r(self.p95_duration, 3),
            "mean_duration_s": r(self.mean_duration, 3),
            "retry_rate": r(self.retry_rate),
            "tool_error_rate": r(self.tool_error_rate),
            "kb_added": self.kb_added,
            "kb_retrieved": self.kb_retrieved,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "verified": self.verified,
            "verifiable": self.verifiable,
            "retried": self.retried,
            "tool_calls": self.tool_calls,
            "tool_errors": self.tool_errors,
        }


@dataclass
class Alert:
    severity: str
    metric: str
    message: str
    value: Optional[float] = None
    threshold: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "severity": self.severity,
            "metric": self.metric,
            "value": self.value,
            "threshold": self.threshold,
            "message": self.message,
        }


@dataclass
class HealthReport:
    day: date
    generated_at: datetime
    metrics: DayMetrics
    moving_avg_7d: Dict[str, Optional[float]]
    moving_avg_30d: Dict[str, Optional[float]]
    baseline_volume: Optional[float]
    baseline_p95: Optional[float]
    volume_delta_vs_baseline: Optional[float]
    p95_delta_vs_baseline: Optional[float]
    alerts: List[Alert] = field(default_factory=list)

    def to_dict(self) -> Dict