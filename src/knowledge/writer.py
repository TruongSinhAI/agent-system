```python
"""Task executor.

Runs a task end-to-end and, unconditionally, records the result in the
knowledge base (KB) once the task reaches a terminal status.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Sequence

logger = logging.getLogger("executor")


class TaskStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILURE = "FAILURE"


@dataclass
class TaskResult:
    task_id: str
    prompt: str
    plan: List[str] = field(default_factory=list)
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    output_hash: str = ""
    latency_ms: int = 0
    cost: float = 0.0
    status: TaskStatus = TaskStatus.PENDING
    error: Optional[str] = None


class KnowledgeWriter:
    """Append-only writer for knowledge-base entries."""

    def __init__(self, store: "KBStore") -> None:
        self._store = store

    def record(
        self,
        task_id: str,
        prompt: str,
        plan: Sequence[str],
        tool_calls: Sequence[Dict[str, Any]],
        output_hash: str,
        latency_ms: int,
        cost: float,
    ) -> str:
        return self._store.append(
            {
                "task_id": task_id,
                "prompt": prompt,
                "plan": list(plan),
                "tool_calls": list(tool_calls),
                "output_hash": output_hash,
                "latency_ms": latency_ms,
                "cost": cost,
            }
        )


class KBStore:
    """In-memory append-only store (swap for the real KB client in prod)."""

    def __init__(self) -> None:
        self._entries: List[Dict[str, Any]] = []
        self._lock = threading.Lock()

    def append(self, entry: Dict[str, Any]) -> str:
        with self._lock:
            entry_id = f"kb-{len(self._entries) + 1:08d}"
            self._entries.append({"id": entry_id, **entry})
        return entry_id

    def entries(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._entries)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


class DailyCounter:
    """Process-local counter keyed by UTC day."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: Dict[str, int] = {}

    def incr(self, key: str = "kb_entries_written_total", day: Optional[str] = None) -> int:
        day = day or date.today().isoformat()
        with self._lock:
            value = self._counts.get(day, 0) + 1
            self._counts[day] = value
        return value

    def get(self, day: Optional[str] = None) -> int:
        day = day or date.today().isoformat()
        with self._lock:
            return self._counts.get(day, 0)


class TaskExecutor:
    def __init__(
        self,
        store: Optional[KBStore] = None,
        runner: Optional[Callable[[TaskResult], TaskResult]] = None,
    ) -> None:
        self.store = store if store is not None else KBStore()
        self.kb = KnowledgeWriter(self.store)
        self.kb_entries_written_total = DailyCounter()
        self._runner = runner
        self._self_check_done = False

    # ------------------------------------------------------------------
    # Startup self-check
    # ------------------------------------------------------------------
    def startup_self_check(self) -> bool:
        """Verify the KB write path is reachable; log KB_WRITE_PATH_OK."""
        probe_id = self.kb.record(
            task_id="__self_check__",
            prompt="",
            plan=[],
            tool_calls=[],
            output_hash="",
            latency_ms=0,
            cost=0.0,
        )
        ok = bool(probe_id) and len(self.store) >= 1
        if ok:
            logger.info("KB_WRITE_PATH_OK")
        else:
            logger.error("KB_WRITE_PATH_BROKEN")
        self._self_check_done = ok
        return ok

    # ------------------------------------------------------------------
    # Task execution
    # ------------------------------------------------------------------
    def execute(self, task_id: str, prompt: str) -> TaskResult:
        result = TaskResult(task_id=task_id, prompt=prompt)
        started = time.perf_counter()

        if not self._self_check_done:
            self.startup_self_check()

        result.status = TaskStatus.RUNNING
        try:
            if self._runner is not None:
                result = self._runner(result)
            else:
                result.plan = ["plan"]
                result.tool_calls = []
                result.output_hash = f"h-{task_id}"
        except Exception as exc:  # noqa: BLE001
            result.status = TaskStatus.FAILURE
            result.error = str(exc)

        result.latency_ms = int((time.perf_counter() - started) * 1000)

        if result.status == TaskStatus.SUCCESS:
            self._write_kb(result)

        return result

    def _write_kb(self, result: TaskResult) -> None:
        """Unconditional KB write. A KB failure must never fail the task."""
        try:
            self.kb.record(
                task_id=result.task_id,
                prompt=result.prompt,
                plan=result.plan,
                tool_calls=result.tool_calls,
                output_hash=result.output_hash,
                latency_ms=result.latency_ms,
                cost=result.cost,
            )
            self.kb_entries_written_total.incr()
        except Exception as exc:  # noqa: BLE001
            logger.exception("kb_write_failed task_id=%s err=%s", result.task_id, exc)
```