```python
"""PostTaskReflection — end-of-task reflection hook.

Invoked from the executor's ``finally`` block so that a reflection entry is
always written, even when the task raised or was cancelled.

Extracted per task:
  * task_type
  * tools / APIs used
  * duration_ms
  * retry_count
  * one-line summary

Writes:
  * a normal entry via ``KnowledgeStore.upsert`` with
    ``key=f'{task_type}:{outcome_signature}'`` and ``confidence=0.6``
  * a ``near_miss`` entry (``confidence=0.8``) when the task required a
    retry, took a fallback path, or exceeded the p90 duration

Guarantees:
  * at most ONE write per task (``_written_tasks`` guard)
  * dedupe on ``key`` — a repeated identical task refreshes ``hits``
    instead of duplicating the entry

Expected config (config/settings.yaml):

    reflection:
      enabled: true
      min_duration_ms: 250
"""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

NORMAL_CONFIDENCE = 0.6
NEAR_MISS_CONFIDENCE = 0.8

NEAR_MISS_KINDS = ("near_miss",)


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ReflectionConfig:
    """Mirrors the ``reflection:`` block of config/settings.yaml."""

    enabled: bool = True
    min_duration_ms: int = 250
    p90_duration_ms: Optional[int] = None  # optional override; else measured

    @classmethod
    def from_settings(cls, settings: Mapping[str, Any]) -> "ReflectionConfig":
        block = (settings or {}).get("reflection", {}) or {}
        return cls(
            enabled=bool(block.get("enabled", True)),
            min_duration_ms=int(block.get("min_duration_ms", 250)),
            p90_duration_ms=(
                int(block["p90_duration_ms"])
                if block.get("p90_duration_ms") is not None
                else None
            ),
        )


# --------------------------------------------------------------------------- #
# Reflection record
# --------------------------------------------------------------------------- #
@dataclass
class TaskReflection:
    task_id: str
    task_type: str
    outcome: str
    summary: str
    tools: Sequence[str] = field(default_factory=tuple)
    apis: Sequence[str] = field(default_factory=tuple)
    duration_ms: int = 0
    retry_count: int = 0
    fallback_used: bool = False
    error: Optional[str] = None

    @property
    def outcome_signature(self) -> str:
        """Stable, low-cardinality signature of how the task ended."""
        parts = [self.outcome or "unknown"]
        if self.retry_count:
            parts.append(f"r{self.retry_count}")
        if self.fallback_used:
            parts.append("fb")
        if self.tools:
            parts.append("+".join(sorted(set(self.tools))))
        return ":".join(parts)

    @property
    def key(self) -> str:
        return f"{self.task_type}:{self.outcome_signature}"

    @property
    def near_miss(self) -> bool:
        return bool(self.retry_count or self.fallback_used)


# --------------------------------------------------------------------------- #
# Module
# --------------------------------------------------------------------------- #
class PostTaskReflection:
    """Builds and persists a reflection entry for a finished task."""

    def __init__(
        self,
        knowledge_store: Any,
        config: Optional[ReflectionConfig] = None,
        *,
        p90_provider: Optional[Any] = None,
    ) -> None:
        self.store = knowledge_store
        self.config = config or ReflectionConfig()
        self._p90_provider = p90_provider
        self._written_tasks: set[str] = set()

    # -- public API -------------------------------------------------------- #
    def reflect(self, record: TaskReflection) -> Optional[dict]:
        """Write the reflection for ``record``. Returns the stored entry."""
        if not self.config.enabled:
            return None

        if record.task_id in self._written_tasks:
            logger.debug("reflection skipped (already written): %s", record.task_id)
            return None
        self._written_tasks.add(record.task_id)

        if record.duration_ms < self.config.min_duration_ms:
            logger.debug(
                "reflection skipped (duration %dms < min %dms): %s",
                record.duration_ms,
                self.config.min_duration_ms,
                record.task_id,
            )
            return None

        entry = self._build(record)
        try:
            return self.store.upsert(key=entry["key"], **entry)
        except Exception:  # pragma: no cover - reflection must never break a task
            logger.exception("PostTaskReflection upsert failed for %s", record.key)
            return None

    @contextmanager
    def instrument(self, task_id: str, task_type: str):
        """Context manager that times a task and reflects in ``finally``."""
        started = time.perf_counter()
        state: dict[str, Any] = {"retry_count": 0, "fallback_used": False}
        outcome, error = "ok", None
        try:
            yield state
        except BaseException as exc:  # noqa: BLE001
            outcome, error = "error", f"{type(exc).__name__}: {exc}"
            raise
        finally:
            duration_ms = int((time.perf_counter() - started) * 1000)
            self.reflect(
                TaskReflection(
                    task_id=task_id,
                    task_type=task_type,
                    outcome=outcome,
                    summary=build_summary(task_type, outcome, state),
                    tools=tuple(state.get("tools", ()) or ()),
                    apis=tuple(state.get("apis", ()) or ()),
                    duration_ms=duration_ms,
                    retry_count=int(state.get("retry_count", 0) or 0),
                    fallback_used=bool(state.get("fallback_used", False)),
                    error=error,
                )
            )

    # -- internals --------------------------------------------------------- #
    def _build(self, record: TaskReflection) -> dict:
        p90 = self._p90_ms()
        near_miss = record.near_miss or (p90 is not None and record.duration_ms > p90)
        return {
            "key": record.key,
            "task_type": record.task_type,
            "outcome": record.outcome,
            "outcome_signature": record.outcome_signature,
            "summary": record.summary,
            "tools": list(dict.fromkeys(record.tools)),
            "apis": list(dict.fromkeys(record.apis)),
            "duration_ms": record.duration_ms,
            "retry_count": record.retry_count,
            "fallback_used": record.fallback_used,
            "kind": "near_miss" if near