```python
"""Graded task outcome model and durable task-event trace persistence.

This module replaces the previous binary ``ok: bool`` task result with a graded
outcome record::

    {
        "status": "success" | "partial_success" | "success_with_retry" | "degraded",
        "attempts": int,
        "retries": int,
        "human_corrections": int,
        "latency_ms": int,
        "token_cost": int,
        "confidence": float
    }

Every task -- successful *and* failed -- is persisted as one JSON line in
``data/traces/task_events.jsonl`` together with its ``task_type``, a stable hash
of the inputs, the tool calls it made, and the graded outcome.

A migration helper (:func:`migrate_backfill_task_events`) replays legacy logs
for the trailing N days (default 7) and backfills the trace file so that
historical tasks become queryable alongside new ones.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import enum
import hashlib
import json
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

__all__ = [
    "TaskStatus",
    "TaskOutcome",
    "ToolCall",
    "TaskEvent",
    "TaskEventStore",
    "record_task",
    "migrate_backfill_task_events",
    "TERMINAL_STATUSES",
    "UNSUCCESSFUL_STATUSES",
    "SCHEMA_VERSION",
]

SCHEMA_VERSION = 2

DEFAULT_TRACE_PATH = Path("data") / "traces" / "task_events.jsonl"
DEFAULT_BACKFILL_DAYS = 7

TERMINAL_STATUSES = frozenset({"success", "partial_success", "success_with_retry", "degraded"})
UNSUCCESSFUL_STATUSES = frozenset({"partial_success", "degraded"})


# --------------------------------------------------------------------------
# Graded outcome
# --------------------------------------------------------------------------
class TaskStatus(str, enum.Enum):
    """Graded terminal status of a task.

    ``success``           -- completed on the first attempt, no intervention.
    ``partial_success``   -- completed but with reduced scope/quality.
    ``success_with_retry``-- completed, but only after at least one retry.
    ``degraded``          -- completed with fallback behaviour / reduced
                             capability (e.g. cached or heuristic answer).
    """

    SUCCESS = "success"
    PARTIAL_SUCCESS = "partial_success"
    SUCCESS_WITH_RETRY = "success_with_retry"
    DEGRADED = "degraded"

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.value

    @property
    def is_successful(self) -> bool:
        """True unless the task ended in an unsuccessful graded state."""
        return self.value not in UNSUCCESSFUL_STATUSES

    @property
    def needs_attention(self) -> bool:
        return self.value in UNSUCCESSFUL_STATUSES

    @classmethod
    def coerce(cls, value: "TaskStatus | str") -> "TaskStatus":
        if isinstance(value, cls):
            return value
        try:
            return cls(str(value).strip().lower())
        except ValueError as exc:  # pragma: no cover - defensive
            valid = ", ".join(s.value for s in cls)
            raise ValueError(f"unknown task status {value!r}; expected one of: {valid}") from exc


def _coerce_confidence(value: Any) -> float:
    if value is None:
        return 1.0
    conf = float(value)
    if conf < 0.0 or conf > 1.0:
        raise ValueError(f"confidence must be within [0, 1], got {conf!r}")
    return round(conf, 6)


@dataclass(slots=True)
class TaskOutcome:
    """Graded result of a single task execution."""

    status: TaskStatus | str
    attempts: int = 1
    retries: int = 0
    human_corrections: int = 0
    latency_ms: int = 0
    token_cost: int = 0
    confidence: float = 1.0
    error: str | None = None

    def __post_init__(self) -> None:
        self.status = TaskStatus.coerce(self.status)
        self.attempts = max(1, int(self.attempts))
        self.retries = max(0, int(self.retries))
        self.human_corrections = max(0, int(self.human_corrections))
        self.latency_ms = max(0, int(self.latency_ms))
        self.token_cost = max(0, int(self.token_cost))
        self.confidence = _coerce_confidence(self.confidence)
        # Keep the graded status internally consistent with the counters.
        if self.retries > 0 and self.status is TaskStatus.SUCCESS:
            self.status = TaskStatus.SUCCESS_WITH_RETRY
        if self.attempts > self.retries + 1 and self.status is TaskStatus.SUCCESS and self.retries == 0:
            self.status = TaskStatus.SUCCESS_WITH_RETRY

    # -- serialisation ---------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": self.status.value,
            "attempts": self.attempts,
            "retries": self.retries,
            "human_corrections": self.human_corrections,
            "latency_ms": self.latency_ms,
            "token_cost": self.token_cost,
            "confidence": self.confidence,
        }
        if self.error:
            payload["error"] = self.error
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "TaskOutcome":
        return cls(
            status=payload.get("status", TaskStatus.DEGRADED),
            attempts=payload.get("attempts", 1),
            retries=payload.get("retries", 0),
            human_corrections=payload.get("human_corrections", 0),
            latency_ms=payload.get("latency_ms", 0),
            token_cost=payload.get("token_cost", 0),
            confidence=payload.get("confidence", 1.0),
            error=payload.get("error"),
        )

    # -- convenience -----------------------------------------------------
    @property
    def is_successful(self) -> bool:
        return self.status.is_successful

    def __bool__(self) -> bool:  # backwards compatibility with `if result:`
        return self.is_successful


@dataclass(slots=True)
class ToolCall:
    """A single tool invocation performed while executing a task."""

    name: str
    arguments_hash: str | None = None
    ok: bool = True
    latency_ms: int = 0
    token_cost: int = 0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "arguments_hash": self.arguments_hash,
            "ok": bool(self.ok),
            "latency_ms": int(self.latency_ms),
            "token_cost": int(self.token_cost),
        }
        if self.error:
            payload["error"] = self.error
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ToolCall":
        return cls(
            name=str(payload.get("name", "unknown")),
            arguments_hash=payload.get("arguments_hash"),
            ok=bool(payload.get("ok", True)),
            latency_ms=int(payload.get("latency_ms", 0) or 0),
            token_cost=int(payload.get("token_cost", 0) or 0),
            error=payload