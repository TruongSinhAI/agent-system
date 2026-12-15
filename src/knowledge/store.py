Persistent knowledge base.

This module implements a self-updating knowledge base that learns from every
completed task.  It is dependency-free (stdlib only): the durable store is an
append-only JSONL log at ``knowledge/entries.jsonl`` and the retrieval index is
an in-memory vector index rebuilt from that log on startup.  A legacy SQLite
backend (``~/.system/kb.sqlite`` with an FTS5 index) is retained for the
keyword search path.

Auto-capture pipeline
---------------------
Every successful task is captured by ``post_commit_hook(task_result)``, which
builds a structured entry

``{task_id, timestamp, task_type, normalized_prompt, tool_call_sequence,
  duration_ms, tokens, output_hash, tags[]}``

and appends it to ``knowledge/entries.jsonl``.  Before the entry is appended it
is compared against the in-memory vector index; if its embedding is at least
``DEDUP_THRESHOLD`` (0.92) cosine-similar to an existing entry the two runs
collapse into that entry and its ``seen_count`` counter is incremented instead
of writing a duplicate line.

``KnowledgeStore.add(entry)``
    Dedup-check, append (or bump ``seen_count``), and insert/update the vector.
    Returns the stored entry.

``KnowledgeStore.search(query, k=5)``
    Cosine similarity over the in-memory index, blended with ``seen_count``.
    Returns up to *k* ``(entry, score)`` pairs.

``KnowledgeStore.get(task_id)``
    Exact lookup by task id.

``KnowledgeStore.rebuild()``
    Reload the JSONL log and reconstruct the vector index (called on startup).

Legacy SQLite backend
---------------------
``KnowledgeBase`` owns the database and exposes three operations:

``KnowledgeBase.upsert(entry)``
    Insert or update one entry, keyed by ``(kind, key)``.  A repeat write for
    the same key refreshes ``value``, bumps ``hit_count`` and ``last_used_at``
    and nudges ``score`` back toward 1.0.  Returns the row id.

``KnowledgeBase.query(text, k=5)``
    Full-text search over the index, ranked by FTS5 relevance blended with the
    stored ``score``.  Matching rows have their ``hit_count``/``last_used_at``
    bumped.  Returns up to *k* dicts.

``KnowledgeBase.decay(entry_id)``
    Multiply ``score`` by ``DECAY_FACTOR`` (clamped at ``SCORE_FLOOR``) so that
    entries that stop being retrieved fade out of the ranking.

Entry schema
------------
``id``                  row id (autoincrement)
``kind``                ``task_pattern`` | ``error_fix`` | ``prompt_variant`` | ``tool_usage``
``key``                 normalized lookup key (e.g. the argument-stripped task template)
``value``               payload (JSON text: prompt, tool sequence, duration, ...)
``source_task_id``      id of the task that produced the entry
``hit_count``           number of retrievals
``last_used_at``        unix timestamp of the most recent retrieval
``score``               retrieval-weighted relevance, decays over time

Wiring
------
``post_commit_hook(task_result)`` is registered on the task executor's
post-commit hook.  Every successful task writes exactly one capture entry keyed
by the normalized task signature (the prompt template with arguments stripped)
and stores the successful prompt, the tool call sequence and the wall-clock
duration.  Before this hook existed the ~1188 daily successful runs were
discarded; they now land in the knowledge base.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

KB_DIR = Path(os.path.expanduser("~")) / ".system"
KB_PATH = KB_DIR / "kb.sqlite"

CAPTURE_DIR = Path(os.path.expanduser("~")) / ".system" / "knowledge"
CAPTURE_PATH = CAPTURE_DIR / "entries.jsonl"

DEFAULT_TOP_K = 5
DECAY_FACTOR = 0.85
SCORE_FLOOR = 0.05
SCORE_CEILING = 4.0
HIT_BOOST = 0.15

EMBED_DIM = 256
DEDUP_THRESHOLD = 0.92
SEEN_WEIGHT = 0.02
SEEN_CAP = 1.0

KINDS = ("task_pattern", "error_fix", "prompt_variant", "tool_usage")

ENTRY_FIELDS = (
    "id",
    "kind",
    "key",
    "value",
    "source_task_id",
    "hit_count",
    "last_used_at",
    "score",
)

CAPTURE_FIELDS = (
    "task_id",
    "timestamp",
    "task_type",
    "normalized_prompt",
    "tool_call_sequence",
    "duration_ms",
    "tokens",
    "output_hash",
    "tags",
    "seen_count",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_entries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL,
    key             TEXT NOT NULL,
    value           TEXT NOT NULL,
    source_task_id  TEXT,
    hit_count       INTEGER NOT NULL DEFAULT 0,
    last_used_at    REAL NOT NULL,
    score           REAL NOT NULL DEFAULT 1.0,
    UNIQUE (kind, key)
);
CREATE INDEX IF NOT EXISTS idx_kb_kind_score ON kb_entries (kind, score DESC);
CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5(
    key,
    value,
    content='kb_entries',
    content_rowid='id',
    tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS kb_entries_ai AFTER INSERT ON kb_entries BEGIN
    INSERT INTO kb_fts (rowid, key, value) VALUES (new.id, new.key, new.value);
END;
CREATE TRIGGER IF NOT EXISTS kb_entries_au AFTER UPDATE OF key, value ON kb_entries BEGIN
    INSERT INTO kb_fts (kb_fts, rowid, key, value)
        VALUES ('delete', old.id, old.key, old.value);
    INSERT INTO kb_fts (rowid, key, value) VALUES (new.id, new.key, new.value);
END;
CREATE TRIGGER IF NOT EXISTS kb_entries_ad AFTER DELETE ON kb_entries BEGIN
    INSERT INTO kb_fts (kb_fts, rowid, key, value)
        VALUES ('delete', old.id, old.key, old.value);
END;
"""


# --------------------------------------------------------------------------- #
# Normalization / signatures
# --------------------------------------------------------------------------- #
_ARG_RE = re.compile(r"\([^()]*\)")
_QUOTED_RE = re.compile(r"(['\"])[^'\"]*\1")
_URL_RE = re.compile(r"\b(?:https?://|file://)\S+")
_PATH_RE = re.compile(r"(?:/|\.{1,2}/)[\w./-]+")
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{7,}\b")
_WS_RE = re.compile(r"\s+")


def normalize(text: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace."""
    out = []
    for ch in text.lower():
        out.append(ch if ch.isalnum() or ch.isspace() else " ")
    return " ".join("".join(out).split())


def task_signature(text: str) -> str:
    """Normalized task template: arguments, paths, urls and