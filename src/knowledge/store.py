"""Persistent knowledge base.

This module implements a self-updating knowledge base that learns from every
completed task.  It is dependency-free (stdlib only): the backend is a single
SQLite database at ``~/.system/kb.sqlite`` with an FTS5 full-text index over
the ``key``/``value`` columns.

Backend
-------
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
post-commit hook.  Every successful task writes exactly one ``task_pattern``
entry keyed by the normalized task signature (the prompt template with
arguments stripped) and stores the successful prompt, the tool call sequence
and the wall-clock duration.  Before this hook existed the ~1188 daily
successful runs were discarded; they now land in the knowledge base.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

KB_DIR = Path(os.path.expanduser("~")) / ".system"
KB_PATH = KB_DIR / "kb.sqlite"

DEFAULT_TOP_K = 5
DECAY_FACTOR = 0.85
SCORE_FLOOR = 0.05
SCORE_CEILING = 4.0
HIT_BOOST = 0.15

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
    """Normalized task template: arguments, paths, urls and literals stripped.

    ``"refactor(auth/login.py, timeout=30) and rerun pytest -k 42"`` collapses
    to ``"refactor and rerun pytest"`` so that structurally identical tasks
    collide on