"""Post-task reflection hook: distill successful task traces into procedure cards.

Wired into the agent lifecycle via ``on_task_complete``. The hook only learns
when (a) the ``learning.enabled`` flag is set and (b) the same ``task_type`` has
been observed at least ``learning.min_observations`` times, so that a single
lucky run never overwrites a proven procedure.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Iterable, Mapping, Sequence

# --------------------------------------------------------------------------- #
# Core data model
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ToolCall:
    """A single, fully-argumented tool invocation."""

    name: str
    args: Mapping[str, Any] = field(default_factory=dict)

    def normalized(self) -> str:
        return f"{self.name}({json.dumps(self.args, sort_keys=True, default=str)})"


@dataclass(frozen=True)
class ValidationCheck:
    """An assertion that the agent ran to confirm partial progress."""

    name: str
    passed: bool
    detail: str = ""


@dataclass(frozen=True)
class TaskTrace:
    """Everything we know about one completed task execution."""

    task_id: str
    task_type: str
    goal: str
    tool_calls: Sequence[ToolCall]
    validation_checks: Sequence[ValidationCheck] = ()
    artifact_shape: Mapping[str, Any] = field(default_factory=dict)
    tokens_used: int = 0
    latency_ms: int = 0
    success: bool = True
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @property
    def steps(self) -> int:
        return len(self.tool_calls)

    @property
    def fingerprint(self) -> str:
        """Stable id for the normalized playbook (used for dedupe + audit)."""
        return hashlib.sha256(self.playbook_body.encode("utf-8")).hexdigest()[:16]

    @property
    def playbook_body(self) -> str:
        return normalize_playbook(self)


class EntryKind(str, Enum):
    PROCEDURE = "procedure"
    OBSERVATION = "observation"


@dataclass(frozen=True)
class Entry:
    """A unit of long-term memory held by the KnowledgeStore."""

    kind: str
    task_type: str
    content: str
    metrics: Mapping[str, Any] = field(default_factory=dict)
    fingerprint: str = ""
    created_from: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "task_type": self.task_type,
            "content": self.content,
            "metrics": dict(self.metrics),
            "fingerprint": self.fingerprint,
            "created_from": self.created_from,
        }


# --------------------------------------------------------------------------- #
# Playbook normalization
# --------------------------------------------------------------------------- #


def _render_artifact(shape: Mapping[str, Any]) -> str:
    if not shape:
        return "none"
    return json.dumps(shape, sort_keys=True, default=str)


def normalize_playbook(trace: TaskTrace) -> str:
    """Flatten a trace into a deterministic, human-auditable playbook string.

    Sections: goal, ordered tool calls with args, validation checks, artifact.
    """
    lines: list[str] = []
    lines.append(f"GOAL: {trace.goal.strip()}")
    lines.append("")
    lines.append("STEPS:")
    if trace.tool_calls:
        for i, call in enumerate(trace.tool_calls, start=1):
            lines.append(f"  {i}. {call.normalized()}")
    else:
        lines.append("  (no tool calls)")
    lines.append("")
    lines.append("VALIDATION:")
    if trace.validation_checks:
        for check in trace.validation_checks:
            status = "ok" if check.passed else "fail"
            suffix = f" — {check.detail}" if check.detail else ""
            lines.append(f"  - [{status}] {check.name}{suffix}")
    else:
        lines.append("  - (none recorded)")
    lines.append("")
    lines.append(f"ARTIFACT: {_render_artifact(trace.artifact_shape)}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Configuration + event bus
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class LearningConfig:
    enabled: bool = False
    min_observations: int = 3

    @classmethod
    def from_mapping(cls, cfg: Mapping[str, Any] | None) -> "LearningConfig":
        section = (cfg or {}).get("learning", {}) or {}
        return cls(
            enabled=bool(section.get("enabled", False)),
            min_observations=int(section.get("min_observations", 3)),
        )

    def is_gating_open(self) -> bool:
        return self.enabled and self.min_observations > 0


class EventName(str, Enum):
    PLAYBOOK_UPDATED = "PLAYBOOK_UPDATED"


class EventBus:
    """Minimal publish/subscribe bus used for auditability."""

    def __init__(self) -> None:
        self._subscribers: dict[str, list[Callable[[Mapping[str, Any]], None]]] = {}
        self.audit_log: list[dict[str, Any]] = []

    def subscribe(self, event: str, handler: Callable[[Mapping[str, Any]], None]) -> None:
        self._subscribers.setdefault(event, []).append(handler)

    def emit(self, event: str, payload: Mapping[str, Any]) -> None:
        record = {"event": event, **payload}
        self.audit_log.append(record)
        for handler in self._subscribers.get(event, ()):  # noqa: B007
            handler(record)


# --------------------------------------------------------------------------- #
# Knowledge store
# --------------------------------------------------------------------------- #


class KnowledgeStore:
    """Append-oriented memory with a 'best procedure' slot per task_type."""

    def __init__(self) -> None:
        self._entries: list[Entry] = []
        self._best: dict[str, Entry] = {}
        self._observations: dict[str, int] = {}

    def add(self, entry: Entry) -> Entry:
        self._entries.append(entry)
        return entry

    def observe(self, task_type: str) -> int:
        count = self._observations.get(task_type, 0) + 1
        self._observations[task_type] = count
        return count

    def observations(self, task_type: str) -> int:
        return self._observations.get(task_type, 0)

    def best(self, task_type: str) -> Entry | None:
        return self._best.get(task_type)

    def set_best(self, task_type: str, entry: Entry) -> None:
        self._best[task_type] = entry

    def by_kind(self, kind: str, task_type: str | None = None) -> list[Entry]:
        return [
            e
            for e in self._entries
            if e.kind == kind and (task_type is None or e.task_type == task_type)
        ]

    def __len__(self) -> int:
        return len(self._entries)


# --------------------------------------------------------------------------- #
# Comparison
# --------------------------------------------------------------------------- #


def is_shorter(candidate: TaskTrace, incumbent: TaskTrace) -> tuple[bool, list[str]]:
    """Return (should_replace, reasons).

    Replacement requires *strict* improvement on at least one axis and no
    regression on the others — otherwise a noisy fast run can degrade a slow
    but reliable procedure.
    """
    axes = {
        "steps": (candidate.steps, incumbent.steps),
        "tokens":