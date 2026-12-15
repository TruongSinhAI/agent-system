"""Task outcome taxonomy and reporting metrics.

Replaces the previous binary success/failure outcome with a four-state
taxonomy and decomposes the reported metric from a single saturated
"Success rate" number into (hard_success_rate, degraded_rate,
mean_quality_score).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable, Sequence


class Outcome(str, Enum):
    """Four-state task outcome taxonomy."""

    SUCCESS = "SUCCESS"          # completed first try, non-empty, within p95
    DEGRADED = "DEGRADED"        # completed, but retried / timed out /
                                 # empty output / exceeded p95 latency
    PARTIAL = "PARTIAL"          # some subtasks completed, others did not
    FAILED = "FAILED"            # no subtask completed


TERMINAL_OUTCOMES = frozenset({Outcome.SUCCESS, Outcome.DEGRADED})


@dataclass
class TaskResult:
    """Raw per-task telemetry used to classify an outcome."""

    task_id: str
    completed: bool
    subtasks_total: int = 1
    subtasks_completed: int = 0
    retry_count: int = 0
    timed_out: bool = False
    latency_s: float = 0.0
    latency_baseline_s: float = 0.0
    output: str = ""
    p95_latency_s: float = 0.0


def classify(result: TaskResult) -> Outcome:
    """Map raw telemetry onto the four-state taxonomy."""
    if result.subtasks_completed == 0:
        return Outcome.FAILED
    if result.subtasks_completed < result.subtasks_total:
        return Outcome.PARTIAL
    if not result.completed:
        return Outcome.FAILED

    output_nonempty = bool(result.output.strip())
    retried = result.retry_count > 0
    over_p95 = result.p95_latency_s > 0 and result.latency_s > result.p95_latency_s

    if retried or result.timed_out or not output_nonempty or over_p95:
        return Outcome.DEGRADED
    return Outcome.SUCCESS


def quality_score(result: TaskResult) -> float:
    """Quality in [0, 1] from retry_count, latency ratio, and emptiness.

    Each component is penalised independently and the worst case is clamped
    at 0.0:

      retry penalty      : 1.0 for 0 retries, decaying with retry_count
      latency penalty    : 1.0 at/below baseline, decaying above it
      emptiness penalty  : 0.0 when output is empty, 1.0 otherwise
    """
    retry_penalty = 1.0 / (1.0 + 0.5 * max(result.retry_count, 0))

    if result.latency_baseline_s > 0:
        latency_ratio = result.latency_s / result.latency_baseline_s
    else:
        latency_ratio = 1.0
    latency_penalty = 1.0 / (1.0 + max(latency_ratio - 1.0, 0.0))

    output_nonempty = 1.0 if result.output.strip() else 0.0

    score = 0.4 * retry_penalty + 0.4 * latency_penalty + 0.2 * output_nonempty
    return max(0.0, min(1.0, score))


@dataclass
class Report:
    n_tasks: int
    hard_success_rate: float
    degraded_rate: float
    mean_quality_score: float
    counts: dict = field(default_factory=dict)

    def __str__(self) -> str:
        pct = lambda x: f"{100.0 * x:.1f}%"
        return (
            f"n={self.n_tasks} "
            f"hard_success={pct(self.hard_success_rate)} "
            f"degraded={pct(self.degraded_rate)} "
            f"mean_quality={self.mean_quality_score:.3f}"
        )


def report(results: Sequence[TaskResult]) -> Report:
    """Decomposed metric: (hard_success_rate, degraded_rate, mean_quality).

    The old single "Success rate" collapsed SUCCESS and DEGRADED into one
    saturated figure (e.g. 981 tasks at 100.0%). This returns the tuple so
    the saturated number is decomposed into its components.
    """
    n = len(results)
    if n == 0:
        return Report(0, 0.0, 0.0, 0.0, {})

    outcomes = [classify(r) for r in results]
    scores = [quality_score(r) for r in results]

    counts = {o: outcomes.count(o) for o in Outcome}
    hard_success = counts[Outcome.SUCCESS] / n
    degraded = counts[Outcome.DEGRADED] / n

    return Report(
        n_tasks=n,
        hard_success_rate=hard_success,
        degraded_rate=degraded,
        mean_quality_score=sum(scores) / n,
        counts=counts,
    )


def metric_tuple(results: Iterable[TaskResult]) -> tuple:
    """(hard_success_rate, degraded_rate, mean_quality_score)."""
    r = report(list(results))
    return (r.hard_success_rate, r.degraded_rate, r.mean_quality_score)