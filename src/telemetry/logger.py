"""Task telemetry layer for sysctl.

Appends one JSON record per completed task to ``logs/telemetry.jsonl`` and
exposes windowed aggregate metrics through the ``sysctl metrics`` CLI command.

The logger is deliberately non-blocking: task executors hand off a record to an
in-process queue and a background daemon thread performs the file I/O.  No
telemetry failure may ever alter the task success path.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TELEMETRY_PATH = REPO_ROOT / "logs" / "telemetry.jsonl"

MAX_QUEUE_SIZE = 10_000
FLUSH_INTERVAL_S = 0.25
SHUTDOWN_TIMEOUT_S = 5.0

RECORD_FIELDS = (
    "ts",
    "task_id",
    "type",
    "prompt_tokens",
    "completion_tokens",
    "cost_usd",
    "latency_ms",
    "tool_calls",
    "retries",
    "kb_hits",
    "kb_ids_used",
    "outcome",
)

# --------------------------------------------------------------------------- #
# Record model
# --------------------------------------------------------------------------- #


@dataclass
class TaskRecord:
    """One telemetry record per task execution."""

    ts: str
    task_id: str
    type: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    latency_ms: float
    tool_calls: List[str] = field(default_factory=list)
    retries: int = 0
    kb_hits: int = 0
    kb_ids_used: List[str] = field(default_factory=list)
    outcome: str = "ok"

    def to_json(self) -> str:
        payload = {name: getattr(self, name) for name in RECORD_FIELDS}
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False, sort_keys=True)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# --------------------------------------------------------------------------- #
# Non-blocking logger
# --------------------------------------------------------------------------- #


class TelemetryLogger:
    """Append-only JSONL writer backed by a bounded queue and a daemon thread.

    ``emit`` never blocks on disk I/O and never raises; when the queue is full
    the oldest record is dropped so that producers keep moving.
    """

    def __init__(self, path: Optional[Path] = None, *, enabled: bool = True) -> None:
        self.path = Path(path) if path else DEFAULT_TELEMETRY_PATH
        self.enabled = enabled
        self._queue: "queue.Queue[TaskRecord]" = queue.Queue(maxsize=MAX_QUEUE_SIZE)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._dropped = 0
        if self.enabled:
            self._start()

    # -- lifecycle --------------------------------------------------------- #

    def _start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._run, name="telemetry-writer", daemon=True
            )
            self._thread.start()
            atexit.register(self.close)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                record = self._queue.get(timeout=FLUSH_INTERVAL_S)
            except queue.Empty:
                continue
            batch: List[TaskRecord] = [record]
            while len(batch) < 256:
                try:
                    batch.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            self._write_batch(batch)

    def _write_batch(self, batch: Sequence[TaskRecord]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                for record in batch:
                    handle.write(record.to_json())
                    handle.write("\n")
        except Exception:  # telemetry must never break the caller
            self._dropped += len(batch)

    def close(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is None or not thread.is_alive():
            return
        deadline = time.monotonic() + SHUTDOWN_TIMEOUT_S
        while not self._queue.empty() and time.monotonic() < deadline:
            time.sleep(0.01)
        thread.join(timeout=SHUTDOWN_TIMEOUT_S)

    # -- producer API ------------------------------------------------------ #

    def emit(self, record: TaskRecord) -> None:
        if not self.enabled:
            return
        try:
            self._queue.put_nowait(record)
        except queue.Full:
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(record)
            except Exception:
                self._dropped += 1
        except Exception:
            self._dropped += 1

    @property
    def dropped(self) -> int:
        return self._dropped


_LOGGER: Optional[TelemetryLogger] = None


def get_logger() -> TelemetryLogger:
    global _LOGGER
    if _LOGGER is None:
        _LOGGER = TelemetryLogger()
    return _LOGGER


# --------------------------------------------------------------------------- #
# Executor hook
# --------------------------------------------------------------------------- #

PostTaskHook = Callable[[Mapping[str, Any]], None]


def make_post_task_hook(logger: Optional[TelemetryLogger] = None) -> PostTaskHook:
    """Return a hook safe to call after every task, whatever the outcome."""

    telemetry = logger or get_logger()

    def hook(result: Mapping[str, Any]) -> None:
        try:
            record = TaskRecord(
                ts=result.get("ts") or utc_now_iso(),
                task_id=str(result.get("task_id", "")),
                type=str(result.get("type", "unknown")),
                prompt_tokens=int(result.get("prompt_tokens", 0) or 0),
                completion_tokens=int(result.get("completion_tokens", 0) or 0),
                cost_usd=float(result.get("cost_usd", 0.0) or 0.0),
                latency_ms=float(result.get("latency_ms", 0.0) or 0.0),
                tool_calls=[str(t) for t in (result.get("tool_calls") or [])],
                retries=int(result.get("retries", 0) or 0),
                kb_hits=int(result.get("kb_hits", 0) or 0),
                kb_ids_used=[str(k) for k in (result.get("kb_ids_used") or [])],
                outcome=str(result.get("outcome", "ok")),
            )
            telemetry.emit(record)
        except Exception:
            # Swallowed by design: the task already succeeded or failed on its
            # own merits; telemetry never changes that.
            pass

    return hook


class TaskExecutor:
    """Minimal executor showing the wiring; real executors register the same hook."""

    def __init__(self, logger: Optional[TelemetryLogger] = None) -> None:
        self.hooks: List[PostTaskHook] = [make_post_task_hook(logger)]

    def run(self, task: Callable[[], Mapping[str, Any]]) -> Mapping[str, Any]:
        started = time.perf_counter()
        try:
            result = dict(task())
        except Exception as exc:  # record the failure, then re-raise unchanged