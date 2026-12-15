"""Task outcome classification and reporting.

Replaces the previous boolean `success` field on task records with a
five-class outcome taxonomy so that a reported 100% success rate can be
audited rather than assumed.

Outcome classes
---------------
clean_success      first attempt, no warnings, no coercion, no fallbacks
degraded_success   completed, but via fallback path / schema coercion /
                   timeout retry / empty result
recovered          failed, then succeeded after retry
partial            some subtasks completed, others did not
failure            did not complete

Every task record now also carries `attempts`, `total_latency_ms`,
`tokens_used`, `fallbacks_triggered`, and a `near_miss` flag for tasks
that logged a WARNING or coerced a type.
"""

from __future__ import annotations

import enum
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence


class TaskOutcome(enum.Enum):
    """Five-class outcome taxonomy for a single task."""

    CLEAN_SUCCESS = "clean_success"
    DEGRADED_SUCCESS = "degraded_success"
    RECOVERED = "recovered"
    PARTIAL = "partial"
    FAILURE = "failure"

    @property
    def is_completed(self) -> bool:
        return self in (
            TaskOutcome.CLEAN_SUCCESS,
            TaskOutcome.DEGRADED_SUCCESS,
            TaskOutcome.RECOVERED,
            TaskOutcome.PARTIAL,
        )

    @property
    def weight(self) -> float:
        """Credit assigned to this class in the weighted score."""
        return {
            TaskOutcome.CLEAN_SUCCESS: 1.0,
            TaskOutcome.DEGRADED_SUCCESS: 0.75,
            TaskOutcome.RECOVERED: 0.60,
            TaskOutcome.PARTIAL: 0.35,
            TaskOutcome.FAILURE: 0.0,
        }[self]


# Ordered for stable report rendering.
OUTCOME_ORDER: tuple[TaskOutcome, ...] = (
    TaskOutcome.CLEAN_SUCCESS,
    TaskOutcome.DEGRADED_SUCCESS,
    TaskOutcome.RECOVERED,
    TaskOutcome.PARTIAL,
    TaskOutcome.FAILURE,
)


@dataclass
class TaskResult:
    """Raw signal gathered by a task executor; input to the classifier."""

    completed: bool = False
    attempts: int = 1
    warnings: Sequence[str] = ()
    fallbacks_triggered: Sequence[str] = ()
    coerced_types: Sequence[str] = ()
    timeout_retries: int = 0
    empty_result: bool = False
    subtasks_total: int = 0
    subtasks_completed: int = 0
    total_latency_ms: float = 0.0
    tokens_used: int = 0
    error: str | None = None


@dataclass
class TaskRecord:
    """Instrumented record emitted by the task runner for every task."""

    task_id: str
    outcome: TaskOutcome
    attempts: int = 1
    total_latency_ms: float = 0.0
    tokens_used: int = 0
    fallbacks_triggered: tuple[str, ...] = ()
    near_miss: bool = False
    near_miss_reasons: tuple[str, ...] = ()
    coerced_types: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    subtasks_completed: int = 0
    subtasks_total: int = 0
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def completed(self) -> bool:
        """Deprecated: boolean view kept only for legacy report readers."""
        return self.outcome.is_completed


def classify_outcome(result: TaskResult) -> TaskOutcome:
    """Map raw executor signals onto the five-class taxonomy.

    Classification order matters: partial and failure are evaluated before
    any success class, so a task with completed subtasks is never reported
    as a clean success.
    """
    if result.subtasks_total > 0:
        if 0 < result.subtasks_completed < result.subtasks_total:
            return TaskOutcome.PARTIAL

    if not result.completed:
        return TaskOutcome.FAILURE

    # Completed. Distinguish degraded from clean.
    degraded = bool(
        result.fallbacks_triggered
        or result.coerced_types
        or result.timeout_retries
        or result.empty_result
    )
    if degraded:
        return TaskOutcome.DEGRADED_SUCCESS

    # Clean only when it worked first time and nothing was flagged.
    if result.attempts > 1:
        return TaskOutcome.RECOVERED
    if result.warnings:
        return TaskOutcome.DEGRADED_SUCCESS

    return TaskOutcome.CLEAN_SUCCESS


def near_miss_reasons(result: TaskResult) -> tuple[str, ...]:
    """Reasons a task counts as a near miss (WARNING or coerced types)."""
    reasons: list[str] = []
    if result.warnings:
        reasons.append(f"warning:{result.warnings[0]}")
    for coerced in result.coerced_types:
        reasons.append(f"coerced:{coerced}")
    if result.empty_result:
        reasons.append("empty_result")
    return tuple(reasons)


def record_from(
    task_id: str,
    result: TaskResult,
    *,
    metadata: Mapping[str, Any] | None = None,
) -> TaskRecord:
    """Build an instrumented record from a raw task result."""
    reasons = near_miss_reasons(result)
    return TaskRecord(
        task_id=task_id,
        outcome=classify_outcome(result),
        attempts=result.attempts,
        total_latency_ms=result.total_latency_ms,
        tokens_used=result.tokens_used,
        fallbacks_triggered=tuple(result.fallbacks_triggered),
        near_miss=bool(reasons),
        near_miss_reasons=reasons,
        coerced_types=tuple(result.coerced_types),
        warnings=tuple(result.warnings),
        subtasks_completed=result.subtasks_completed,
        subtasks_total=result.subtasks_total,
        error=result.error,
        metadata=dict(metadata or {}),
    )


class TaskRunner:
    """Wraps an executor and emits one instrumented record per task.

    The wrapped callable may return either a `TaskResult` or any object with
    a `.completed` attribute; anything else is treated as a bare success.
    """

    def __init__(self, executor: Callable[[str], Any]) -> None:
        self._executor = executor
        self.records: list[TaskRecord] = []

    def run(self, task_id: str, **metadata: Any) -> TaskRecord:
        started = time.perf_counter()
        try:
            raw = self._executor(task_id)
        except Exception as exc:  # noqa: BLE001 - runner must not die
            record = record_from(
                task_id,
                TaskResult(completed=False, error=f"{type(exc).__name__}: {exc}"),
                metadata=metadata,
            )
        else:
            result = _coerce_result(raw)
            record = record_from(task_id, result, metadata=metadata)

        record.total_latency_ms = (time.perf_counter() - started) * 1000.0
        self.records.append(record)
        return record

    def run_many(self, task_ids: Iterable[str]) -> list[TaskRecord]:
        return [self.run(task_id) for task_id in task_ids]


def _coerce_result(raw: Any) -> TaskResult:
    if isinstance(raw, TaskResult):
        return raw
    if isinstance(raw, bool):
        return TaskResult