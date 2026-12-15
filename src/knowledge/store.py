"""Automatic knowledge-capture pipeline.

This module implements a self-updating knowledge base that learns from every
completed task.  It is intentionally dependency-free (stdlib only): the index is
a plain SQLite database and the journal is a set of append-only JSONL shards.

Auto-capture writer
-------------------
An auto-capture writer runs after **every** successful task.  It serializes one
record per run::

    {
      "task_type":                    "refactor",
      "normalized_input_signature":   "normalize config keys",
      "tool_call_sequence":           ["read", "edit", "pytest"],
      "token_cost":                   4821,
      "wall_clock_ms":                1234,
      "output_validation_result":     "pass"
    }

Records are appended to ``knowledge/entries/*.jsonl`` (one shard per UTC day,
e.g. ``knowledge/entries/2024-04-06.jsonl``) and mirrored into the index at
``knowledge/index.sqlite`` (table ``entries`` + ``idx_entries_signature``).

Signature
---------
``task_signature`` is a stable hash of the first three normalized tokens of
``normalized_input_signature`` concatenated with ``task_type``.  It is the
lookup key for both the JSONL shards and the SQLite index.

API
---
``KnowledgeStore.append(entry)``
    Serialize *entry* to the current day's JSONL shard and upsert it into the
    SQLite index.  Returns the computed signature.
``KnowledgeStore.lookup(task_signature, top_k=5)``
    Return up to *top_k* most recently used entries for a signature.

Wiring
------
``post_commit_hook(task_result)`` is registered on the task executor's
post-commit hook.  It converts a successful ``TaskResult`` into an entry and
calls ``KnowledgeStore.append``.  Before this hook existed the ~1188 daily
successful runs were discarded; they now land in the knowledge base.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

KNOWLEDGE_DIR = Path("knowledge")
ENTRIES_DIR = KNOWLEDGE_DIR / "entries"
INDEX_PATH = KNOWLEDGE_DIR / "index.sqlite"

SIGNATURE_TOKENS = 3
DEFAULT_TOP_K = 5

ENTRY_FIELDS = (
    "task_type",
    "normalized_input_signature",
    "tool_call_sequence",
    "token_cost",
    "wall_clock_ms",
    "output_validation_result",
)


# --------------------------------------------------------------------------- #
# Normalization / signatures
# --------------------------------------------------------------------------- #
def normalize(text: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace."""
    out = []
    for ch in text.lower():
        out.append(ch if ch.isalnum() or ch.isspace() else " ")
    return " ".join("".join(out).split())


def normalized_tokens(text: str, count: int = SIGNATURE_TOKENS) -> List[str]:
    """First *count* normalized tokens of *text* (padded with "" if short)."""
    tokens = normalize(text).split()[:count]
    return tokens + [""] * (count - len(tokens))


def task_signature(task_type: str, normalized_input_signature: str) -> str:
    """Hash of the first 3 normalized tokens + task_type."""
    payload = "|".join(normalized_tokens(normalized_input_signature)) + "|" + task_type
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _today_shard() -> Path:
    return ENTRIES_DIR / f"{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"


# --------------------------------------------------------------------------- #
# Store
# --------------------------------------------------------------------------- #
class KnowledgeStore:
    """Append-only JSONL journal plus a SQLite lookup index."""

    def __init__(
        self,
        entries_dir: Path = ENTRIES_DIR,
        index_path: Path = INDEX_PATH,
    ) -> None:
        self.entries_dir = Path(entries_dir)
        self.index_path = Path(index_path)
        self.entries_dir.mkdir(parents=True, exist_ok=True)
        self._conn: Optional[sqlite3.Connection] = None

    # -- index ------------------------------------------------------------- #
    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(str(self.index_path))
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS entries ("
                " signature TEXT NOT NULL,"
                " task_type TEXT NOT NULL,"
                " normalized_input_signature TEXT NOT NULL,"
                " tool_call_sequence TEXT NOT NULL,"
                " token_cost INTEGER NOT NULL,"
                " wall_clock_ms INTEGER NOT NULL,"
                " output_validation_result TEXT NOT NULL,"
                " shard TEXT NOT NULL,"
                " recorded_at REAL NOT NULL)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_entries_signature "
                "ON entries (signature, recorded_at DESC)"
            )
            self._conn.commit()
        return self._conn

    # -- write ------------------------------------------------------------- #
    def append(self, entry: Dict[str, Any]) -> str:
        """Persist *entry* to today's JSONL shard and the SQLite index."""
        task_type = str(entry.get("task_type", "unknown"))
        sig_text = str(entry.get("normalized_input_signature", ""))
        signature = task_signature(task_type, sig_text)

        record = {
            "task_signature": signature,
            "task_type": task_type,
            "normalized_input_signature": sig_text,
            "tool_call_sequence": list(entry.get("tool_call_sequence", [])),
            "token_cost": int(entry.get("token_cost", 0)),
            "wall_clock_ms": int(entry.get("wall_clock_ms", 0)),
            "output_validation_result": str(
                entry.get("output_validation_result", "unknown")
            ),
            "recorded_at": time.time(),
        }

        shard = _today_shard()
        with shard.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")

        conn = self._connect()
        conn.execute(
            "INSERT INTO entries (signature, task_type, normalized_input_signature,"
            " tool_call_sequence, token_cost, wall_clock_ms,"
            " output_validation_result, shard, recorded_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                signature,
                record["task_type"],
                record["normalized_input_signature"],
                json.dumps(record["tool_call_sequence"]),
                record["token_cost"],
                record["wall_clock_ms"],
                record["output_validation_result"],
                shard.name,
                record["recorded_at"],
            ),
        )
        conn.commit()
        return signature

    # -- read -------------------------------------------------------------- #
    def lookup(self, task_signature: str, top_k: int = DEFAULT_TOP_K) -> List[Dict[str, Any]]:
        """Return up to *top_k* most recent entries for *task_signature*."""
        conn = self._connect()
        rows = conn.execute(
            "SELECT task_type, normalized_input_signature, tool_call_sequence,"
            " token_cost