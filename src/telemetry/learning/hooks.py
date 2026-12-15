"""Auto-capture hook: records every task completion (success *and* failure)
into the knowledge base, and seeds the store from the historical run log.

Record schema (one JSON object per line in the knowledge base):

    {
      "task_id":          str,
      "timestamp":        str,   # ISO-8601, UTC, millisecond precision
      "task_type":        str,
      "prompt_signature": str,   # sha256:<16 hex> of the normalized prompt
      "tool_calls":       [ {"name": str, "args_digest": str, "ok": bool, "ms": int} ],
      "tokens_used":      {"prompt": int, "completion": int, "total": int},
      "wall_clock_ms":    int,
      "retry_count":      int,
      "outcome_tags":     [str]  # "success" | "failure" | "exception:<Type>" | ...
    }

The hook is deliberately exception-proof: nothing it does may alter control
flow, raise out of the executor's finally-block, or lose the primary
exception that is already in flight.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

KB_PATH = Path(os.environ.get("KB_PATH", ".kb/tasks.jsonl"))
RUN_LOG_PATH = Path(os.environ.get("RUN_LOG_PATH", ".logs/runs.jsonl"))
SEED_DAYS = int(os.environ.get("KB_SEED_DAYS", "7"))
SEED_EXPECTED_TASKS = int(os.environ.get("KB_SEED_EXPECTED", "333"))

CAPTURE_VERSION = "1"

_TAG_SUCCESS = "success"
_TAG_FAILURE = "failure"
_TAG_TIMEOUT = "timeout"
_TAG_CANCELLED = "cancelled"
_TAG_SEEDED = "seeded:replay"
_TAG_DEGRADED = "degraded:capture-failed"

_WHITESPACE_RE = re.compile(r"\s+")
_TS_FORMATS = ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z")


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _digest(value: Any, limit: int = 16) -> str:
    """Stable short digest of an arbitrary value (prompt, tool args, ...)."""
    if not isinstance(value, str):
        try:
            value = json.dumps(value, sort_keys=True, default=str)
        except Exception:
            value = repr(value)
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:limit]


def _prompt_signature(prompt: Any) -> str:
    if not isinstance(prompt, str):
        try:
            prompt = json.dumps(prompt, sort_keys=True, default=str)
        except Exception:
            prompt = repr(prompt)
    normalized = _WHITESPACE_RE.sub(" ", prompt.strip()).lower()
    return f"sha256:{_digest(normalized)}"


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _coerce_ts(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if isinstance(value, str):
        for fmt in _TS_FORMATS:
            try:
                return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    return None


# --------------------------------------------------------------------------
# Knowledge base (append-only JSONL, thread-safe, idempotent by task_id)
# --------------------------------------------------------------------------

class KnowledgeBase:
    """Append-only structured store of task completion records."""

    def __init__(self, path: Path | str = KB_PATH) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._seen: set[str] = set()
        self._loaded = False

    # -- internals ---------------------------------------------------------

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self.path.exists():
            return
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    tid = rec.get("task_id")
                    if tid:
                        self._seen.add(tid)
        except OSError:
            pass

    # -- public ------------------------------------------------------------

    def has(self, task_id: str) -> bool:
        with self._lock:
            self._ensure_loaded()
            return task_id in self._seen

    def append(self, record: Mapping[str, Any], *, allow_duplicate: bool = False) -> bool:
        """Append one record. Returns False if skipped as a duplicate."""
        task_id = record.get("task_id")
        with self._lock:
            self._ensure_loaded()
           