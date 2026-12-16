```python
"""
post_task_capture.py

Automatic post-task capture hook.

On every successful task completion this module extracts a structured record:

    {
        "task_signature": str,   # stable hash of the task identity
        "intent_class":   str,   # coarse intent bucket
        "tool_sequence":  str,   # canonical "a->b->c" tool trace
        "params_used":    dict,  # tool params actually used
        "duration_ms":    int,   # wall-clock task duration
        "output_hash":    str,   # hash of the task output
    }

and upserts it into the knowledge base with a dedupe key of
`intent_class + tool_sequence`.

Threshold: if the same `task_signature` has already been seen 5+ times, the
duplicate row is skipped and an existing counter row is incremented instead.

The hook is wired into the existing task-completion callback and runs
asynchronously: it never blocks and never fails the parent task.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional

logger = logging.getLogger("post_task_capture")

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

DEDUPE_THRESHOLD = 5          # seen 5+ times -> store counter, not a row
CAPTURE_TIMEOUT_S = 5.0       # never let a slow KB write hang the caller
MAX_QUEUE = 10_000            # drop-oldest backpressure guard


# --------------------------------------------------------------------------
# Record
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class CaptureRecord:
    task_signature: str
    intent_class: str
    tool_sequence: str
    params_used: Dict[str, Any]
    duration_ms: int
    output_hash: str

    def dedupe_key(self) -> str:
        """Dedupe key is intent_class + tool_sequence."""
        return f"{self.intent_class}::{self.tool_sequence}"

    def to_row(self) -> Dict[str, Any]:
        return {
            "task_signature": self.task_signature,
            "intent_class": self.intent_class,
            "tool_sequence": self.tool_sequence,
            "params_used": self.params_used,
            "duration_ms": self.duration_ms,
            "output_hash": self.output_hash,
        }


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------

def _stable_hash(*parts: Any) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(repr(p).encode("utf-8", "replace"))
        h.update(b"\x1f")
    return h.hexdigest()


def _canonical_tool_sequence(trace: Any) -> str:
    if not trace:
        return ""
    if isinstance(trace, str):
        return trace
    names: List[str] = []
    for step in trace:
        if isinstance(step, Mapping):
            names.append(str(step.get("tool") or step.get("name") or step))
        else:
            names.append(str(step))
    return "->".join(names)


def build_record(task: Mapping[str, Any]) -> CaptureRecord:
    """Extract the structured record from a completed task payload."""
    intent_class = str(task.get("intent_class") or task.get("intent") or "unclassified")
    tool_sequence = _canonical_tool_sequence(task.get("tool_sequence") or task.get("tools"))
    params_used = dict(task.get("params_used") or task.get("params") or {})
    duration_ms = int(task.get("duration_ms") or 0)
    output = task.get("output")
    output_hash = _stable_hash(output) if output is not None else ""
    task_signature = _stable_hash(
        task.get("task_id"), intent_class, tool_sequence, sorted(params_used.items())
    )
    return CaptureRecord(
        task_signature=task_signature,
        intent_class=intent_class,
        tool_sequence=tool_sequence,
        params_used=params_used,
        duration_ms=duration_ms,
        output_hash=output_hash,
    )


# --------------------------------------------------------------------------
# Knowledge base upsert
# --------------------------------------------------------------------------

class KnowledgeBase:
    """Minimal KB contract; swap for the real store."""

    def upsert(self, record: CaptureRecord, counter_only: bool) -> None:  # pragma: no cover
        raise NotImplementedError

    def count_signature(self, task_signature: str) -> int:  # pragma: no cover
        raise NotImplementedError

    def increment_counter(self, record: CaptureRecord) -> None:  # pragma: no cover
        raise NotImplementedError


class InMemoryKnowledgeBase(KnowledgeBase):
    def __init__(self) -> None:
        self._rows: Dict[str, Dict[str, Any]] = {}
        self._counters: Dict[str, int] = {}
        self._lock = threading.Lock()

    def count_signature(self, task_signature: str) -> int:
        with self._lock:
            return self._counters.get(task_signature, 0)

    def increment_counter(self, record: CaptureRecord) -> None:
        with self._lock:
            self._counters[record.task_signature] = (
                self._counters.get(record.task_signature, 0) + 1
            )

    def upsert(self, record: CaptureRecord, counter_only: bool) -> None:
        key = record.dedupe_key()
        with self._lock:
            if counter_only:
                self._counters[record.task_signature] = (
                    self._counters.get(record.task_signature, 0) + 1
                )
                return
            existing = self._rows.get(key)
            if existing is None:
                self._rows[key] = {**record.to_row(), "seen": 1}
            else:
                existing.update(record.to_row())
                existing["seen"] = existing.get("seen", 1) + 1
            self._counters[record.task_signature] = (
                self._counters.get(record.task_signature, 0) + 1
            )


# --------------------------------------------------------------------------
# Hook
# --------------------------------------------------------------------------

class PostTaskCaptureHook:
    """Fire-and-forget capture hook. Never blocks, never raises to caller."""

    def __init__(
        self,
        kb: KnowledgeBase,
        threshold: int = DEDUPE_THRESHOLD,
        executor: Optional[concurrent.futures.Executor] = None,
    ) -> None:
        self._kb = kb
        self._threshold = threshold
        self._executor = executor
        self._queue: "asyncio.Queue[CaptureRecord]" | None = None
        self._worker: Optional[asyncio.Task] = None
        self._dropped = 0

    # -- lifecycle ---------------------------------------------------------

    def attach(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        loop = loop or asyncio.get_event_loop()
        self._queue = asyncio.Queue(maxsize=MAX_QUEUE)
        self._worker = loop.create_task(self._run(), name="post-task-capture")

    async def close(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            try:
                await self._worker
            except (asyncio.CancelledError, Exception):
                pass
            self._worker = None

    # -- public entry point (always safe to call) ---------------------------

    def submit(self, task: Mapping[str, Any]) -> None:
        """Enqueue a capture. Swallows every error; never blocks."""
        try:
            record = build_record(task)
        except Exception:
            logger.debug("capture: record extraction failed", exc_info=True)
            return
        try:
            if self._queue is None:
                self._submit_sync(record)
                return
            if self._queue.full():
                try:
                    self._queue.get_nowait()
                    self._dropped += 1
                except asyncio.QueueEmpty:
                    pass
            self._queue.put_nowait(record)
        except Exception:
            logger.debug("capture: enqueue failed", exc_info=True)

    def _submit_sync(self, record: CaptureRecord) -> None:
        try:
            if self._executor is not None:
                self._executor.submit(self._upsert, record)
            else:
                self._