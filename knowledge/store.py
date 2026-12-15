"""Persistent knowledge store for completed tasks (SQLite + JSONL export).

The module exposes :class:`KnowledgeStore`, a small memory for the task
executor.  Every task that finishes successfully is written to the store, and
every task that is about to run first consults the store for the most similar
prior tasks.

Storage layout
--------------

``~/.system/kb.sqlite``
    SQLite database holding one row per entry (the authoritative record).
    ``steps`` and ``tools_used`` are stored as JSON arrays; ``embeddings`` is
    stored as a packed little-endian float32 blob.

``~/.system/kb.jsonl``
    Mirror export rewritten after every mutation.  One JSON object per line::

        {
          "id":             str,        # uuid4 hex, unique
          "task_signature": str,        # normalised task fingerprint (dedup key)
          "intent":         str,        # free-text description of the task
          "steps":          [str],      # ordered step descriptions
          "tools_used":     [str],      # tool names, in call order
          "duration_ms":    int,
          "outcome":        str,        # "success" | "failure" | ...
          "created_at":     str,        # ISO-8601 UTC
          "hits":           int,
          "last_hit_at":    str | None, # ISO-8601 UTC
          "embeddings":     [float],    # L2-normalised, length EMBEDDING_DIM
        }

Public interface
----------------

``add(entry)``
    Persist a new entry and return its id.  ``embeddings`` may be omitted; it
    is then derived from ``intent`` with a deterministic hashing embedder, so
    the store never needs a network or a model download to work.

``search(query, k=5)``
    Cosine similarity over the cached embeddings, highest first.

``record_hit(id)``
    Bump the hit counter and stamp ``last_hit_at``.

``prune(stale_days=90)``
    Drop entries untouched for longer than ``stale_days`` and return how many
    were removed.

:func:`attach` wires a store into a task executor: ``search()`` before
execution to pull the top-3 similar prior tasks, ``add()`` on success.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import struct
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

EMBEDDING_DIM = 256
HOME = Path.home()
DEFAULT_DB = HOME / ".system" / "kb.sqlite"
DEFAULT_EXPORT = HOME / ".system" / "kb.jsonl"

_FIELDS = (
    "id",
    "task_signature",
    "intent",
    "steps",
    "tools_used",
    "duration_ms",
    "outcome",
    "created_at",
    "hits",
    "last_hit_at",
)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def task_signature(task_type: str, description: str) -> str:
    """Normalised fingerprint used to deduplicate and group entries."""
    normalised = " ".join(description.lower().split())
    return _sha256(f"{task_type.strip().lower()}::{normalised}")[:16]


def _hash_embed(text: str, dim: int = EMBEDDING_DIM) -> List[float]:
    vec = [0.0] * dim
    for token in text.lower().split():
        h = int(_sha256(token)[:8], 16)
        vec[h % dim] += 1.0
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [v / norm for v in vec]


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _pack(vec: Sequence[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def _unpack(blob: bytes, dim: int = EMBEDDING_DIM) -> List[float]:
    n = len(blob) // 4
    return list(struct.unpack(f"<{n}f", blob[: n * 4]))


_SCHEMA = """
CREATE TABLE IF NOT EXISTS knowledge (
    id             TEXT PRIMARY KEY,
    task_signature TEXT NOT NULL,
    intent         TEXT NOT NULL,
    steps          TEXT NOT NULL DEFAULT '[]',
    tools_used     TEXT NOT NULL DEFAULT '[]',
    duration_ms    INTEGER NOT NULL DEFAULT 0,
    outcome        TEXT NOT NULL DEFAULT 'success',
    created_at     TEXT NOT NULL,
    hits           INTEGER NOT NULL DEFAULT 0,
    last_hit_at    TEXT,
    embeddings     BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS knowledge_signature ON knowledge(task_signature);
CREATE INDEX IF NOT EXISTS knowledge_last_hit ON knowledge(last_hit_at);
"""


class KnowledgeStore:
    """SQLite-backed store of completed tasks, with a JSONL mirror."""

    def __init__(self,
                 db_path: str | os.PathLike = DEFAULT_DB,
                 export_path: str | os.PathLike = DEFAULT_EXPORT,
                 dim: int = EMBEDDING_DIM) -> None:
        self.db_path = Path(db_path)
        self.export_path = Path(export_path)
        self.dim = dim
        self._lock = threading.Lock()
        self._cache: Dict[str, List[float]] = {}
        self.db_path