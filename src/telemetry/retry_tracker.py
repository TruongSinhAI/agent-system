```python
"""recovery_telemetry.py

Instrument and persist 'near-miss' events: recoveries that never surface as
failures (tool-call retries, fallback model/tool switches, validation retries,
recovered timeouts, and tasks that only succeeded after parameter mutation).

Every near-miss is recorded as a ``RecoveryEvent`` and aggregated into:

  * ``recovery_rate``          -- share of tasks/steps that required recovery
  * ``recovery_triggers``      -- top-10 leaderboard of recovery causes

Recovery events are attached to their Knowledge-Base (KB) entries so that
retrieved patterns carry their own known failure modes.
"""

from __future__ import annotations

import enum
import json
import os
import threading
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field, asdict
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

__all__ = [
    "RecoveryTrigger",
    "RecoveryResolution",
    "RecoveryEvent",
    "RecoveryRecorder",
    "RecoveryAggregate",
    "RecoveryAwareKnowledgeBase",
    "instrument_step",
    "global_recorder",
]


# --------------------------------------------------------------------------- #
# Taxonomy
# --------------------------------------------------------------------------- #
class RecoveryTrigger(str, enum.Enum):
    """Why a near-miss happened."""

    TOOL_CALL_RETRY = "tool_call_retry"
    FALLBACK_MODEL_SWITCH = "fallback_model_switch"
    FALLBACK_TOOL_SWITCH = "fallback_tool_switch"
    VALIDATION_RETRY = "validation_retry"
    RECOVERED_TIMEOUT = "recovered_timeout"
    PARAM_MUTATION = "parameter_mutation"
    RATE_LIMIT_BACKOFF = "rate_limit_backoff"
    SCHEMA_COERCION = "schema_coercion"
    EMPTY_RESULT_RETRY = "empty_result_retry"
    UNKNOWN = "unknown"

    @classmethod
    def coerce(cls, value: Any) -> "RecoveryTrigger":
        if isinstance(value, cls):
            return value
        if value is None:
            return cls.UNKNOWN
        text = str(value).strip().lower().replace("-", "_").replace(" ", "_")
        for member in cls:
            if member.value == text or member.name.lower() == text:
                return member
        return cls.UNKNOWN


class RecoveryResolution(str, enum.Enum):
    """How the near-miss was closed out."""

    RECOVERED_SAME_PARAMS = "recovered_same_params"
    RECOVERED_AFTER_MUTATION = "recovered_after_mutation"
    DEGRADED_SUCCESS = "degraded_success"
    PARTIAL_SUCCESS = "partial_success"
    UNRESOLVED = "unresolved"

    @classmethod
    def coerce(cls, value: Any) -> "RecoveryResolution":
        if isinstance(value, cls):
            return value
        if value is None:
            return cls.UNRESOLVED
        text = str(value).strip().lower().replace("-", "_").replace(" ", "_")
        for member in cls:
            if member.value == text or member.name.lower() == text:
                return member
        return cls.UNRESOLVED


# Triggers that imply the task only worked because parameters changed.
MUTATION_TRIGGERS = frozenset(
    {
        RecoveryTrigger.PARAM_MUTATION,
        RecoveryTrigger.SCHEMA_COERCION,
    }
)


# --------------------------------------------------------------------------- #
# Event
# --------------------------------------------------------------------------- #
@dataclass
class RecoveryEvent:
    """A single near-miss that did not escalate into a failure."""

    task_id: str
    step_index: int
    trigger: RecoveryTrigger
    attempts: int
    resolution: RecoveryResolution
    total_extra_cost_ms: float

    # Provenance / enrichment (optional, kept for KB attachment & debugging).
    event_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    timestamp_ms: float = field(
        default_factory=lambda: time.time() * 1000.0
    )
    tool: Optional[str] = None
    model: Optional[str] = None
    fallback_from: Optional[str] = None
    fallback_to: Optional[str] = None
    error_class: Optional[str] = None
    detail: Optional[str] = None
    kb_entry_id: Optional[str] = None
    mutated_params: Dict[str, Any] = field(default_factory=dict)
    labels: Dict[str, str] = field(default_factory=dict)

    # ---------------------------------------------------------------- #
    def __post_init__(self) -> None:
        self.trigger = RecoveryTrigger.coerce(self.trigger)
        self.resolution = RecoveryResolution.coerce(self.resolution)
        self.step_index = int(self.step_index)
        self.attempts = max(1, int(self.attempts))
        self.total_extra_cost_ms = max(0.0, float(self.total_extra_cost_ms))
        if self.resolution is RecoveryResolution.RECOVERED_AFTER_MUTATION:
            self.trigger = RecoveryTrigger.coerce(
                self.trigger
                if self.trigger in MUTATION_TRIGGERS
                else RecoveryTrigger.PARAM_MUTATION
            )

    @property
    def required_mutation(self) -> bool:
        """True when success depended on parameter mutation."""
        return (
            self.trigger in MUTATION_TRIGGERS
            or self.resolution
            is RecoveryResolution.RECOVERED_AFTER_MUTATION
            or bool(self.mutated_params)
        )

    @property
    def is_near_miss(self) -> bool:
        """Recovered (not unresolved) -- i.e. it never surfaced as a failure."""
        return self.resolution is not RecoveryResolution.UNRESOLVED

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["trigger"] = self.trigger.value
        data["resolution"] = self.resolution.value
        return data

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), separators=(",", ":"), default=str)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RecoveryEvent":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        payload = {k: v for k, v in data.items() if k in known}
        payload.setdefault("task_id", "unknown")
        payload.setdefault("step_index", 0)
        payload.setdefault("trigger", RecoveryTrigger.UNKNOWN)
        payload.setdefault("attempts", 1)
        payload.setdefault("resolution", RecoveryResolution.UNRESOLVED)
        payload.setdefault("total_extra_cost_ms", 0.0)
        return cls(**payload)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# Aggregates
# --------------------------------------------------------------------------- #
LEADERBOARD_SIZE = 10


@dataclass
class RecoveryAggregate:
    """Rolling summary of recorded recovery events."""

    total_events: int = 0
    total_tasks: int = 0
    total_steps: int = 0
    tasks_with_recovery: int = 0
    steps_with_recovery: int = 0
    mutation_required_tasks: int = 0
    total_extra_cost_ms: float = 0.0
    max_extra_cost_ms: float = 0.0
    trigger_counts: Counter = field(default_factory=Counter)
    resolution_counts: Counter = field(default_factory=Counter)
    trigger_cost_ms: Counter = field(default_factory=Counter)
    trigger_attempts: Counter = field(default_factory=Counter)

    # ---------------------------------------------------------------- #
    def merge(self, other: "RecoveryAggregate") -> "RecoveryAggregate":
        self.total_events += other.total_events
        self.total_tasks += other.total_tasks