from __future__ import annotations

import json
import statistics
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Deque, Dict, Iterable, List, Optional


METRICS_LOG_STREAM = "task_outcomes"
ALERT_LOG_STREAM = "task_outcome_alerts"
MEDIAN_WINDOW_DAYS = 7
MEDIAN_WINDOW_SECONDS = MEDIAN_WINDOW_DAYS * 24 * 60 * 60
RETRY_ALERT_THRESHOLD = 2
LATENCY_MEDIAN_MULTIPLIER = 2.0


class OutcomeStatus(str, Enum):
    SUCCESS = "success"
    SUCCESS_WITH_RETRY = "success_with_retry"
    PARTIAL = "partial"
    DEGRADED = "degraded"
    FAILED = "failed"


@dataclass
class GradedOutcome:
    """Replaces the old binary success/failure result.

    A task that needed 4 retries, or that came back truncated, no longer
    collapses into a single boolean that the 100.0% figure counts as clean.
    """

    status: OutcomeStatus
    retry_count: int
    first_attempt_latency_ms: float
    p95_latency_ms: float
    tools_attempted: int
    tools_succeeded: int
    output_truncated: bool
    fallback_used: bool
    task_signature: str
    task_id: str = ""
    emitted_at_ms: float = field(default_factory=lambda: time.time() * 1000.0)

    def to_log_record(self) -> Dict[str, object]:
        record = asdict(self)
        record["status"] = self.status.value
        record["emitted_at_ms"] = self.emitted_at_ms
        return record


def classify(
    *,
    produced_output: bool,
    complete_output: bool,
    retry_count: int,
    tools_attempted: int,
    tools_succeeded: int,
    fallback_used: bool,
) -> OutcomeStatus:
    if not produced_output:
        return OutcomeStatus.FAILED
    if not complete_output:
        return OutcomeStatus.PARTIAL
    if retry_count > 0 and (tools_succeeded < tools_attempted or fallback_used):
        return OutcomeStatus.DEGRADED
    if retry_count > 0:
        return OutcomeStatus.SUCCESS_WITH_RETRY
    return OutcomeStatus.SUCCESS


class RollingMedianLatency:
    """Per-task_signature rolling 7-day median of first-attempt latency."""

    def __init__(self, window_seconds: int = MEDIAN_WINDOW_SECONDS) -> None:
        self._window_seconds = window_seconds
        self._samples: Dict[str, Deque[tuple[float, float]]] = defaultdict(deque)

    def record(self, task_signature: str, latency_ms: float, now_ms: Optional[float] = None) -> None:
        now_ms = now_ms if now_ms is not None else time.time() * 1000.0
        bucket = self._samples[task_signature]
        bucket.append((now_ms, latency_ms))
        self._evict(task_signature, now_ms)

    def median(self, task_signature: str, now_ms: Optional[float] = None) -> Optional[float]:
        now_ms = now_ms if now_ms is not None else time.time() * 1000.0
        self._evict(task_signature, now_ms)
        bucket = self._samples[task_signature]
        if not bucket:
            return None
        return statistics.median(value for _, value in bucket)

    def _evict(self, task_signature: str, now_ms: float) -> None:
        bucket = self._samples[task_signature]
        cutoff = now_ms - self._window_seconds * 1000.0
        while bucket and bucket[0][0] < cutoff:
            bucket.popleft()


class OutcomeMetrics:
    def __init__(self, log_sink=None, alert_sink=None) -> None:
        self._log_sink = log_sink
        self._alert_sink = alert_sink
        self.medians = RollingMedianLatency()

    def emit(self, outcome: GradedOutcome) -> List[str]:
        record = outcome.to_log_record()
        self._write(METRICS_LOG_STREAM, record)

        self.medians.record(
            outcome.task_signature,
            outcome.first_attempt_latency_ms,
            now_ms=outcome.emitted_at_ms,
        )

        alerts: List[str] = []
        if outcome.retry_count > RETRY_ALERT_THRESHOLD:
            alerts.append("retry_count_exceeded")
        baseline = self.medians.median(
            outcome.task_signature, now_ms=outcome.emitted_at_ms
        )
        if (
            baseline is not None
            and outcome.first_attempt_latency_ms
            > LATENCY_MEDIAN_MULTIPLIER * baseline
        ):
            alerts.append("latency_above_2x_7d_median")
        if outcome.output_truncated:
            alerts.append("output_truncated")

        for alert in alerts:
            self._write(
                ALERT_LOG_STREAM,
                {
                    "alert": alert,
                    "task_signature": outcome.task_signature,
                    "task_id": outcome.task_id,
                    "retry_count": outcome.retry_count,
                    "first_attempt_latency_ms": outcome.first_attempt_latency_ms,
                    "rolling_7d_median_latency_ms": baseline,
                    "output_truncated": outcome.output_truncated,
                    "emitted_at_ms": outcome.emitted_at_ms,
                },
            )
        return alerts

    def _write(self, stream: str, payload: Dict[str, object]) -> None:
        line = json.dumps(payload, sort_keys=True)
        if self._log_sink is not None:
            self._log_sink(stream, line)