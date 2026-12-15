```python
"""Post-task distillation hook.

Runs after EVERY completed task (success or failure) and promotes repeated
successful patterns into a durable knowledge base.

Store layout
------------
knowledge_base/
    entries/{task_id}.json      one structured learning per promoted task
    signatures.json             recurrence ledger keyed by task_signature
    index.json                  entry index (task_id -> last_used_at)

Entry schema
------------
{
  "task_id": str,
  "task_signature": str,        sha256(normalized prompt + tool sequence)
  "tool_sequence": [str, ...],
  "args_hash": str,             sha256 of canonicalised tool args
  "duration_ms": int,
  "tokens": int,
  "retry_count": int,
  "verification_evidence": {...},
  "reusable_pattern": bool,
  "created_at": iso8601,
  "last_used_at": iso8601,
  "recurrence": int
}

Writes are gated on task_signature recurrence >= 2, so only patterns that have
actually repeated are promoted. The store is capped at 5,000 entries with LRU
eviction ordered by ``last_used_at``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

KB_ROOT = Path(os.environ.get("KB_ROOT", "knowledge_base"))
ENTRIES_DIR = KB_ROOT / "entries"
SIGNATURES_FILE = KB_ROOT / "signatures.json"
INDEX_FILE = KB_ROOT / "index.json"

MAX_ENTRIES = 5_000
RECURRENCE_THRESHOLD = 2
SCHEMA_VERSION = 1

_LOCK = threading.RLock()


# --------------------------------------------------------------------------
# normalisation / hashing
# --------------------------------------------------------------------------

_WS_RE = re.compile(r"\s+")
_NUM_RE = re.compile(r"\b\d+\b")


def normalize_prompt(prompt: str) -> str:
    """Collapse whitespace, case, and volatile numerals so that near-identical
    prompts collapse onto one signature."""
    text = (prompt or "").strip().lower()
    text = _NUM_RE.sub("<n>", text)
    text = _WS_RE.sub(" ", text)
    return text


def _canonical(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _canonical(value[k]) for k in sorted(value, key=str)}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    return value


def _sha256(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def args_hash(args: Any) -> str:
    return _sha256(json.dumps(_canonical(args), sort_keys=True, default=str))


def tool_sequence_hash(tool_sequence: Sequence[str]) -> str:
    return _sha256("|".join(tool_sequence or []))


def task_signature(prompt: str, tool_sequence: Sequence[str]) -> str:
    """Normalized prompt + tool sequence hash."""
    return _sha256(f"{normalize_prompt(prompt)}::{tool_sequence_hash(tool_sequence)}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


# --------------------------------------------------------------------------
# task record
# --------------------------------------------------------------------------


@dataclass
class CompletedTask:
    task_id: str
    prompt: str
    tool_sequence: List[str]
    args: List[Any] = field(default_factory=list)
    duration_ms: int = 0
    tokens: int = 0
    retry_count: int = 0
    verification_evidence: Dict[str, Any] = field(default_factory=dict)
    ok: bool = True
    reusable_pattern: Optional[bool] = None


# --------------------------------------------------------------------------
# persistent stores
# --------------------------------------------------------------------------


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return default


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{uuid.uuid4().hex[:8]}")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


class SignatureLedger:
    """Recurrence counter per task_signature."""

    def __init__(self, path: Path = SIGNATURES_FILE) -> None:
        self.path = path
        self._data: Dict[str, Dict[str, Any]] = _read_json(path, {})

    def bump(self, signature: str) -> int:
        rec = self._data.get(signature)
        if rec is None:
            rec = {"count": 0, "first_seen_at": _now()}
            self._data[signature] = rec
        rec["count"] = int(rec.get("count", 0)) + 1
        rec["last_seen_at"] = _now()
        _write_json_atomic(self.path, self._data)
        return rec["count"]

    def count(self, signature: str) -> int:
        rec = self._data.get(signature)
        return int(rec.get("count", 0)) if rec else 0

    def flush(self) -> None:
        _write_json_atomic(self.path, self._data)


class EntryStore:
    """Capped, LRU-evicted store of promoted learnings."""

    def __init__(self, directory: Path = ENTRIES_DIR, index_path: Path = INDEX_FILE,
                 max_entries: int = MAX_ENTRIES) -> None:
        self.dir = directory
        self.index_path = index_path
        self.max_entries = max_entries
        self._index: Dict[str, Dict[str, Any]] = _read_json(index_path, {})

    # -- reads -------------------------------------------------------------
    def get(self, task_id: str) -> Optional[Dict[str, Any]]:
        path = self.dir / f"{task_id}.json"
        if not path.exists():
            return None
        entry = _read_json(path, None)
        if entry is None:
            return None
        self.touch(task_id)
        return entry

    def touch(self, task_id: str) -> None:
        rec = self._index.get(task_id)
        if rec is None:
            return
        rec["last_used_at"] = _now()
        _write_json_atomic(self.index_path, self._index)

    # -- writes ------------------------------------------------------------
    def put(self, entry: Dict[str, Any]) -> List[str]:
        task_id = entry["task_id"]
        path = self.dir / f"{task_id}.json"
        _write_json_atomic(path, entry)
        self._index[task_id] = {
            "task_signature": entry["task_signature"],
            "created_at": entry["created_at"],
            "last_used_at": entry["last_used_at"],
        }