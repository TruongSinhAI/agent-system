"""Persistent store of reusable task patterns (SQLite + vector index).

The module exposes :class:`KnowledgeStore`, a small knowledge base that keeps
learned execution patterns -- procedures, facts, pitfalls and tool usages --
in a single SQLite database plus a nearest-neighbour vector index.

Storage layout
--------------

``knowledge/knowledge.db``
    SQLite database holding one row per entry (the authoritative record) and,
    when neither ``sqlite-vec`` nor ``FAISS`` is importable, a BLOB column
    used by the pure-python linear-scan fallback index.

``knowledge/index.faiss``
    Optional FAISS ``IndexFlatIP`` mirror, used only when FAISS is available.

``knowledge/store.jsonl``
    Append-only trace log written automatically after every task that finishes
    with ``success=True``.  One JSON object per line::

        {
          "task_signature":       str,   # normalised task fingerprint (dedup key)
          "tool_call_sequence":   [str], # tool names, in call order
          "args_hash":            str,   # sha256 of the canonicalised args
          "duration_ms":          int,
          "token_cost":           int,
          "output_checksum":      str,   # sha256 of the task output
          "timestamp":            str,   # ISO-8601 UTC
        }

    The log is deduplicated by ``task_signature`` -- a repeated identical task
    refreshes the existing record instead of appending a new one -- and is
    capped at ``TRACE_MAX_ENTRIES`` (10,000) with LRU eviction, so the store
    never grows without bound.

Vector backend selection is automatic: ``sqlite-vec`` > ``FAISS`` > pure
python.  All three expose the same tiny interface (``upsert`` / ``delete`` /
``search`` / ``count``), so the store behaves identically whichever one is
active; :attr:`KnowledgeStore.backend` reports what was chosen.

Entry schema::

    {
      "id":             str,   # uuid4 hex, unique
      "kind":           str,   # "procedure" | "fact" | "pitfall" | "tool_usage"
      "task_type":      str,   # coarse task bucket, e.g. "file_edit"
      "text":           str,   # the reusable knowledge, embedded verbatim
      "source_task_id": str,   # task that produced this entry ("" if unknown)
      "embedding":      [float],  # L2-normalised, length EMBEDDING_DIM
      "created_at":     str,   # ISO-8601 UTC
      "last_used_at":   str,   # ISO-8601 UTC
      "use_count":      int,
      "success_count":  int,
      "fail_count":     int,
      "confidence":     float, # Beta(1,1) posterior mean in (0, 1)
    }

``embedding`` is optional on input: when omitted it is derived from ``text``
with a deterministic hashing embedder, so the store never needs a network or a
model download to work.  Supply your own vector to override that default.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

EMBEDDING_DIM = 256
TRACE_FILE = "knowledge/store.jsonl"
TRACE_MAX_ENTRIES = 10_000


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def task_signature(task_type: str, description: str) -> str:
    """Normalised fingerprint used to deduplicate trace records."""
    normalised = " ".join(description.lower().split())
    return _sha256(f"{task_type.strip().lower()}::{normalised}")[:16]


def args_hash(args: Dict[str, Any]) -> str:
    canonical = json.dumps(args, sort_keys=True, default=str)
    return _sha256(canonical)[:16]


def _hash_embed(text: str, dim: int = EMBEDDING_DIM) -> List[float]:
    vec = [0.0] * dim
    for token in text.lower().split():
        h = int(_sha256(token)[:8], 16)
        vec[h % dim] += 1.0
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [v / norm for v in vec]


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


class TraceWriter:
    """Append-only JSONL trace log with dedup-by-signature and LRU eviction."""

    def __init__(self, path: str | os.PathLike = TRACE_FILE,
                 max_entries: int = TRACE_MAX_ENTRIES) -> None:
        self.path = Path(path)
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._order: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sig = rec.get("task_signature")
                if sig:
                    self._order[sig] = rec

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".jsonl.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            for rec in self._order.values():
                fh.write(json.dumps(rec, sort_keys=True) + "\n")
        os.replace(tmp, self.path)

    def append(self, record: Dict[str, Any]) -> None:
        sig = record["task_signature"]
        with self._lock:
            self._order.pop(sig, None)          # dedup: refresh in place
            self._order[sig] = record
            while len(self._order) > self.max_entries:
                self._order.popitem(last=False)  # LRU eviction
            self._flush()

    def __len__(self) -> int:
        return len(self._order)


class KnowledgeStore:
    def __init__(self, db_path: str = "knowledge/knowledge.db",
                 trace_path: str = TRACE_FILE) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.traces = TraceWriter(trace_path)
        self.backend = "python"

    def record_trace(self, task_type: str, description: