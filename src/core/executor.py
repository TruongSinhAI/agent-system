```python
"""Executor instrumentation: per-task structured traces.

Records one trace record per task into an append-only ``traces/`` store and
propagates a ``trace_id`` through every tool invocation.

Design notes
------------
* Trace writes are best-effort: every write is wrapped in ``try/except`` so a
  failing store can never fail the task itself.
* Records are newline-delimited JSON (``.jsonl``), one object per line, which
  keeps the store append-only and cheap to compact.
* ``compact()`` enforces a 30-day retention window and is safe to run from a
  scheduler or at executor startup.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

TRACE_DIR = Path(os.environ.get("EXECUTOR_TRACE_DIR", "traces"))
RETENTION_DAYS = int(os.environ.get("EXECUTOR_TRACE_RETENTION_DAYS", "30"))
_TRACE_LOCK = threading.Lock()


def new_trace_id() -> str:
    """A trace id is propagated to every tool invocation for one task."""
    return uuid.uuid4().hex


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class ToolCallTrace:
    """One tool invocation inside a task."""

    name: str
    trace_id: str
    started_at: str
    duration_ms: int = 0
    ok: bool = True
    error: Optional[str] = None
    token_in: int = 0
    token_out: int = 0
    retry_of: Optional[str] = None


@dataclass
class TaskTrace:
    """Structured per-task trace record."""

    trace_id: str
    task_type: str
    started_at: str
    duration_ms: int
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    token_in: int = 0
    token_out: int = 0
    retry_count: int = 0
    quality_score: Optional[float] = None
    kb_entries_injected: List[str] = field(default_factory=list)
    finished_at: str = ""
    schema_version: int = 1

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), default=str)


class TraceStore:
    """Append-only JSONL store with 30-day retention compaction."""

    def __init__(self, root: Path | str = TRACE_DIR, retention_days: int = RETENTION_DAYS):
        self.root = Path(root)
        self.retention_days = retention_days
        self._buffer: List[str] = []

    # ---------------------------------------------------------------- writes
    def append(self, record: TaskTrace) -> None:
        """Append one trace record. Never raises."""
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            day = record.started_at[:10]
            path = self.root / f"{day}.jsonl"
            with _TRACE_LOCK:
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(record.to_json() + "\n")
        except Exception:
            # Trace failures must never fail the task.
            pass

    # ----------------------------------------------------------------- reads
    def iter_records(self, since: Optional[datetime] = None) -> Iterable[Dict[str, Any]]:
        try:
            for path in sorted(self.root.glob("*.jsonl")):
                with path.open("r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except Exception:
                            continue
                        if since is None or rec.get("started_at", "") >= since.isoformat():
                            yield rec
        except Exception:
            return

    # ------------------------------------------------------------ retention
    def cutoff(self) -> datetime:
        return _utcnow() - timedelta(days=self.retention_days)

    def compact(self, now: Optional[datetime] = None) -> Dict[str, int]:
        """Drop records older than the retention window. Never raises.

        Returns ``{"files_removed": n, "records_dropped": n}``.
        """
        now = now or _utcnow()
        cutoff = now - timedelta(days=self.retention_days)
        stats = {"files_removed": 0, "records_dropped": 0}
        try:
            if not self.root.exists():
                return stats
            for path in sorted(self.root.glob("*.jsonl")):
                day = path.stem
                try:
                    day_dt = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
                except Exception:
                    continue
                if day_dt < cutoff - timedelta(days=1):
                    try:
                        path.unlink()
                        stats["files_removed"] += 1
                    except Exception:
                        pass
                    continue
                # Partial-day file: rewrite without expired lines.
                kept: List[str] = []
                try:
                    with path.open("r", encoding="utf-8") as fh:
                        for line in fh:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                rec = json.loads(line)
                            except Exception:
                                continue
                            if rec.get("started_at", "") >= cutoff.isoformat():
                                kept.append(line)
                            else:
                                stats["records_dropped"] += 1
                    if len(kept) == 0:
                        path.unlink()
                        stats["files_removed"] += 1
                    elif len(kept) != stats["records_dropped"]:
                        tmp = path.with_suffix(".jsonl.tmp")
                        with tmp.open("w", encoding="utf-8") as fh:
                            fh.write("\n".join(kept) + "\n")
                        shutil.move(str(tmp), str(path))
                except Exception:
                    pass
        except Exception:
            pass
        return stats


STORE = TraceStore()


class TracedExecutor:
    """Wraps a task runner, recording a trace per task and a trace_id per tool."""

    def __init__(
        self,
        store: TraceStore = STORE,
        on_quality: Optional[Callable[[str], Optional[float]]] = None,
    ):
        self.store = store
        self.on_quality = on_quality

    def run(self, task_type: str, run_fn: Callable[..., Any], **kwargs: Any) -> Any:
        trace_id = new_trace_id()
        started = _utcnow()
        t0 = time.monotonic()
        rec = TaskTrace(
            trace_id=trace_id,
            task_type=task_type,
            started_at=started.isoformat(),
            duration_ms=0,
        )
        try:
            result = run_fn(trace_id=trace_id, **kwargs)
        finally:
            rec.duration_ms = int((time.monotonic() - t0) * 1000)
            rec.finished_at = _utcnow().isoformat()
            try:
                if self.on_quality is not None:
                    rec.quality_score = self.on_quality(trace_id)
            except Exception:
                rec.quality_score = None
            self.store.append(rec)
        return result

    # Tool invocations call this to attach the propagated trace id.
    def tool_trace(
        self,
        trace_id: str,
        name: str,
        fn: Callable[..., Any],
        *args: Any,
        token_in: int = 0,
        token_out: int = 0,
        retry_of: Optional[str] = None,
        **kwargs: Any,
    ) -> Any:
        t0 = time.monotonic()
        ok, err = True, None
        try:
            return fn(*args, trace_id=trace_id, **kwargs)
        except Exception as exc:  # recorded, then re-raised by the caller
            ok, err = False, f"{type(exc).__name__}: {exc}"
            raise
        finally:
            try:
                self.store.append(
                    TaskTrace(
                        trace_id=trace_id,
                        task_type=f"tool:{name}",
                        started_at=_utcnow().isoformat(),
                        duration_ms=int((time.monotonic() - t0) * 1000),
                        tool_calls=[
                            {
                                "name": name,
                                "ok": ok,
                                "error": err,
                                "token_in": token_in,
                                "token_out": token_out,
                                "retry_of": retry_of,
                            }
                        ],
                        token_in=token_in,