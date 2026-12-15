```python
"""
outcome.py — 6-class outcome taxonomy for agent/tool task execution.

Replaces the previous binary pass/fail model with:

    SUCCESS            task met its goal within budget, no retry, no fallback
    SUCCESS_DEGRADED   task met its goal but with a quality/effort penalty:
                         - exceeded the latency budget, OR
                         - required at least one retry, OR
                         - fell back to an alternate tool
    PARTIAL            some sub-steps completed, but the task as a whole
                       did not reach its goal
    TIMEOUT            wall-clock / step budget exhausted before completion
    ESCALATED          handed off to a human (or an unresolvable blocker)
    FAILED             terminated with an error and no partial progress

`classify(task_trace)` derives the class from per-step durations, retry
counters and fallback events recorded in the execution trace.

The resolved outcome is persisted alongside every task record, and reporting
now surfaces two rates instead of one:

    strict-success rate      SUCCESS only
    acceptable-success rate  SUCCESS + SUCCESS_DEGRADED
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence


# ---------------------------------------------------------------------------
# Taxonomy
# ---------------------------------------------------------------------------

class Outcome(enum.Enum):
    """Six-class terminal outcome for a task."""

    SUCCESS = "SUCCESS"
    SUCCESS_DEGRADED = "SUCCESS_DEGRADED"
    PARTIAL = "PARTIAL"
    TIMEOUT = "TIMEOUT"
    ESCALATED = "ESCALATED"
    FAILED = "FAILED"

    # -- reporting groupings -------------------------------------------------

    @property
    def is_strict_success(self) -> bool:
        """Counts toward the strict success rate (clean run only)."""
        return self is Outcome.SUCCESS

    @property
    def is_acceptable_success(self) -> bool:
        """Counts toward the acceptable success rate (goal met, any cost)."""
        return self in (Outcome.SUCCESS, Outcome.SUCCESS_DEGRADED)

    @property
    def is_terminal_failure(self) -> bool:
        """Goal not met for any reason."""
        return self not in (
            Outcome.SUCCESS,
            Outcome.SUCCESS_DEGRADED,
        )

    @property
    def reached_goal(self) -> bool:
        return self.is_acceptable_success

    def __str__(self) -> str:  # pragma: no cover - convenience
        return self.value


#: Ordered for stable rendering in reports.
OUTCOME_ORDER: Sequence[Outcome] = (
    Outcome.SUCCESS,
    Outcome.SUCCESS_DEGRADED,
    Outcome.PARTIAL,
    Outcome.TIMEOUT,
    Outcome.ESCALATED,
    Outcome.FAILED,
)

#: Reasons that demote an otherwise-successful task to SUCCESS_DEGRADED.
DEGRADED_LATENCY = "latency_budget_exceeded"
DEGRADED_RETRY = "retry_required"
DEGRADED_FALLBACK = "fallback_used"


# ---------------------------------------------------------------------------
# Trace access helpers
# ---------------------------------------------------------------------------

def _trace_get(trace: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    """Fetch the first present key from a trace mapping."""
    for key in keys:
        if key in trace and trace[key] is not None:
            return trace[key]
    return default


def _as_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int:
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# Classification result
# ---------------------------------------------------------------------------

@dataclass
class Classification:
    """The resolved outcome plus the evidence that produced it."""

    outcome: Outcome
    reasons: List[str] = field(default_factory=list)
    metrics: Dict[str, Any] = field(default_factory=dict)

    def to_record(self) -> Dict[str, Any]:
        """Serializable form persisted next to the task record."""
        return {
            "outcome": self.outcome.value,
            "strict_success": self.outcome.is_strict_success,
            "acceptable_success": self.outcome.is_acceptable_success,
            "reasons": list(self.reasons),
            "metrics": dict(self.metrics),
        }


# ---------------------------------------------------------------------------
# classify()
# ---------------------------------------------------------------------------

def classify(task_trace: Mapping[str, Any]) -> Classification:
    """
    Derive an `Outcome` from an execution trace.

    Expected (all optional, all defensively read) trace fields:

      steps / step_durations
          Per-step records or per-step durations in seconds, e.g.
          ``[{"name": "fetch", "duration_s": 1.2, "status": "ok"}, ...]``
          or a plain list of floats.
      total_duration_s / elapsed_s / wall_clock_s
          Total wall-clock seconds for the task.
      latency_budget_s / duration_budget_s / time_budget_s
          The task's latency budget in seconds.
      retries / retry_count
          Total retry counter.
      step_retries
          Optional per-step retry counts (``{"fetch": 2}``) or a list.
      fallback_events / fallbacks
          Fallback events: a count, a list of ``{"from": ..., "to": ...}``
          records, or a boolean.
      goal_reached / completed / success
          Explicit goal signal, if the executor reported one.
      timeout / timed_out
          Explicit timeout signal.
      escalated / handed_off / human_handoff
          Explicit escalation signal.
      error / exception
          Error payload, if the task errored.
      sub_steps_total / planned_steps
          Planned sub-step count, used to judge PARTIAL progress.

    Precedence (first match wins):

        1. explicit escalation            -> ESCALATED
        2. explicit timeout / budget kill -> TIMEOUT
        3. hard error with no progress    -> FAILED
        4. goal not reached, partial work -> PARTIAL
        5. goal reached + degradation     -> SUCCESS_DEGRADED
        6. goal reached, clean            -> SUCCESS
    """
    trace: Mapping[str, Any] = task_trace or {}
    reasons: List[str] = []

    # -- gather raw signals --------------------------------------------------
    steps: Sequence[Any] = _trace_get(
        trace, "steps", "step_durations", "step_records", "trace", default=()
    ) or ()

    durations: List[float] = []
    step_statuses: List[str] = []
    step_retry_total = 0
    for step in steps:
        if isinstance(step, Mapping):
            d = _as_float(
                _trace_get(
                    step, "duration_s", "duration", "elapsed_s", "seconds", default=None
                )
            )
            if d is not None:
                durations.append(d)
            status = _trace_get(step, "status", "state", default=None)
            if status is not None:
                step_statuses.append(str(status))
            step_retry_total += _as_int(_trace_get(step, "retries", "retry_count"))
        else:
            d = _as_float(step)
            if d is not None:
                durations.append(d)

    total_duration = _as_float(
        _trace_get(
            trace,
            "total_duration_s",
            "elapsed_s",
            "wall_clock_s",
            "duration_s",
            default=None,
        )
    )
    if total_duration is None and durations:
        total_duration = sum(durations)

    latency_budget = _as_float(
        _trace_get(
            trace,
            "latency_budget_s",
            "duration_budget_s",
            "time_budget_s",
            "budget_s",
            default=None,
        )
    )

    retries = _as_int(_trace_get(trace, "retries", "retry_count", "retried"))
    per_step_retries = _trace_get(trace, "step_retries", default=None)
    if isinstance(per_step_retries, Mapping):
        retries += sum(_as_int(v) for v in per_step_retries.values())
    elif isinstance(per_step_retries, Sequence) and not isinstance(per_step_retries, str):
        retries += sum(_as_int(v) for v in per_step_retries)
    retries += step_retry_total

    fallback_raw = _trace_get(trace, "fallback_events", "fallbacks", "fell_back", default=None)
    if isinstance(fallback_raw, bool):
        fallback_count = 1 if fallback_raw else 0
    elif isinstance(fallback_raw, Sequence) and not isinstance(fallback_raw, str):
        fallback_count =