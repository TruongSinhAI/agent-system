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
* A template cache keyed by a normalized ``task_signature`` lets repeated tasks
  replay a stored step sequence instead of re-planning. The fast path is only
  taken when the cached KB entry is fresh (confidence > 0.85, hit_count > 5)
  and the stored steps contain no free-form generation step; any step error or
  tool-schema mismatch falls back to full planning.
"""

from __future__ import annotations

import json
import os
import re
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

# Fast-path gates for the template cache.
TEMPLATE_MIN_CONFIDENCE = 0.85
TEMPLATE_MIN_HITS = 5
# A stored step of this kind forces full planning: its output cannot be replayed.
FREE_FORM_GENERATION_STEPS = frozenset({"generate", "generate_text", "llm_generate", "compose"})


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
    cache_hit: bool = False
    task_signature: str = ""
    fast_path: str = ""  # "replay" | "planned" | "replay_fallback" | ""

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


# ------------------------------------------------------------- template cache
def normalize_signature(task_type: str, params: Optional[Dict[str, Any]] = None) -> str:
    """Collapse a task type plus its parameters into a stable cache key.

    Volatile values (ids, timestamps, free text) are dropped; the remainder is
    lower-cased, punctuation-normalized and hashed so the key is short and