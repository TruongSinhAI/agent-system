from __future__ import annotations

"""Task outcome tracking and reporting.

Replaces the previous binary success boolean with a four-state outcome enum
and records per-task duration_ms, retry_count and tool_call_count.  The
reported metric is now a tuple of

    (success_rate, (p50_duration_ms, p95_duration_ms), retry_rate, degraded_rate)

instead of the old single 'Success rate: 100.0%' float.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable, Sequence


class Outcome(Enum):
    """Four-state task outcome."""

    SUCCESS = "success"
    SUCCESS_WITH_RETRY = "success_with_retry"
    SUCCESS_DEGRADED = "success_degraded"  # fallback path, timeout retry or partial output
    FAILURE = "failure"

    @property
    def succeeded(self) -> bool:
        return self is not Outcome.FAILURE

    @property
    def degraded(self) -> bool:
        return self is Outcome.SUCCESS_DEGRADED


@dataclass
class TaskResult:
    """Per-task record: outcome plus duration/retry/tool-call counters."""

    task_id: str
    outcome: Outcome
    duration_ms: float
    retry_count: int = 0
    tool_call_count: int = 0
    detail: str = ""

    @property
    def succeeded(self) -> bool:
        return self.outcome.succeeded

    @property
    def degraded(self) -> bool:
        return self.outcome.degraded


@dataclass
class RunReport:
    """Aggregate metric: (success_rate, (p50, p95), retry_rate, degraded_rate)."""

    results: Sequence[TaskResult] = field(default_factory=list)

    def metric(self) -> tuple[float, tuple[float, float], float, float]:
        n = len(self.results)
        if n == 0:
            return (0.0, (0.0, 0.0), 0.0, 0.0)

        successes = sum(1 for r in self.results if r.succeeded)
        retries = sum(1 for r in self.results if r.retry_count > 0)
        degraded = sum(1 for r in self.results if r.degraded)

        durations = sorted(r.duration_ms for r in self.results)
        return (
            successes / n,
            (_percentile(durations, 50), _percentile(durations, 95)),
            retries / n,
            degraded / n,
        )

    def format_metric(self) -> str:
        success_rate, (p50, p95), retry_rate, degraded_rate = self.metric()
        return (
            f"success_rate={success_rate:.3f} "
            f"duration_p50_ms={p50:.1f} duration_p95_ms={p95:.1f} "
            f"retry_rate={retry_rate:.3f} degraded_rate={degraded_rate:.3f}"
        )


def _percentile(sorted_values: Sequence[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    k = (len(sorted_values) - 1) * (pct / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = k - lo
    return float(sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac)


def report(results: Iterable[TaskResult]) -> str:
    """Human-readable replacement for 'Success rate: 100.0%'."""
    return RunReport(list(results)).format_metric()