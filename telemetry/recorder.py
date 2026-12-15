"""Task record schema and daily metrics summary.

Extends the task record beyond a binary success/fail flag with structured
observability fields: wall-clock duration, p50/p95 latency, retry count,
tool-call count, token usage and cost, and an output-validation score.

`success_rate` is retained for backwards compatibility but is now a *derived*
metric -- it is never stored on a record and is computed from `Outcome` when
records are aggregated.
"""

from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence


# --------------------------------------------------------------------------
# Outcome
# --------------------------------------------------------------------------


class Outcome(str, Enum):
    SUCCESS = "success"
    FAIL = "fail"
    TIMEOUT = "timeout"
    ERROR = "error"
    CANCELLED = "cancelled"

    @classmethod
    def coerce(cls, value: Any) -> "Outcome":
        if isinstance(value, cls):
            return value
        try:
            return cls(str(value).strip().lower())
        except ValueError:
            return cls.ERROR


# --------------------------------------------------------------------------
# Task record
# --------------------------------------------------------------------------

# Metrics that are reported as daily deltas. Order is stable for output.
DELTA_METRICS: tuple[str, ...] = (
    "tasks",
    "duration_s_total",
    "duration_s_mean",
    "latency_ms_p50",
    "latency_ms_p95",
    "retry_count_total",
    "retry_rate",
    "tool_call_count_total",
    "tool_calls_per_task",
    "tokens_input_total",
    "tokens_output_total",
    "tokens_total",
    "cost_usd_total",
    "cost_usd_mean",
    "validation_score_mean",
    "validation_score_min",
    "success_rate",
)


@dataclass(slots=True)
class TaskRecord:
    """One execution of one task.

    All numeric metrics are structured fields; nothing is packed into a
    free-form blob so that records can be streamed as JSON Lines and
    aggregated without re-parsing.
    """

    task_id: str
    run_id: str
    started_at: datetime
    ended_at: datetime | None = None
    outcome: Outcome = Outcome.SUCCESS

    # wall-clock
    duration_s: float | None = None

    # latency, milliseconds, measured per internal step/attempt
    latency_ms_p50: float | None = None
    latency_ms_p95: float | None = None

    # execution shape
    retry_count: int = 0
    tool_call_count: int = 0

    # token / cost accounting
    tokens_input: int = 0
    tokens_output: int = 0
    cost_usd: float = 0.0

    # output validation, 0.0 (useless) .. 1.0 (fully valid)
    validation_score: float | None = None

    extra: dict[str, Any] = field(default_factory=dict)

    # -- derived ---------------------------------------------------------

    @property
    def success(self) -> bool:
        return self.outcome is Outcome.SUCCESS

    @property
    def success_rate(self) -> float:
        """Derived, never stored. 1.0 for a success, 0.0 otherwise."""
        return 1.0 if self.success else 0.0

    @property
    def tokens_total(self) -> int:
        return self.tokens_input + self.tokens_output

    @property
    def day(self) -> str:
        return self.started_at.astimezone(timezone.utc).date().isoformat()

    def resolved_duration_s(self) -> float | None:
        if self.duration_s is not None:
            return float(self.duration_s)
        if self.ended_at is None:
            return None
        delta = (self.ended_at - self.started_at).total_seconds()
        return delta if delta >= 0 else None

    # -- serialization ---------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "run_id": self.run_id,
            "day": self.day,
            "started_at": _iso(self.started_at),
            "ended