`kb` -- knowledge-base command group for the agent CLI.

Storage is a single SQLite database (default: ``$KB_STORE`` or
``~/.local/share/agent-kb/kb.sqlite3``) carrying an FTS5 full-text index plus a
hashed vector column, so the knowledge base is portable, inspectable and cheap
to back up.

The module is intentionally usable in two ways:

1. As a CLI command group with four subcommands::

       kb query "how do I refactor a module" --limit 5 --task-type refactor
       kb stats
       kb promote 417 --to rules
       kb dedupe --threshold 0.92

   * ``kb query`` runs a hybrid search (FTS5 BM25 + cosine over the vector
     index) and returns the top-k entries with similarity scores, confidence
     and sample_count.
   * ``kb stats`` prints the entry count, the 30-day growth rate, the top
     categories and the stalest entries (oldest ``last_hit_at``).
   * ``kb promote`` graduates an entry into an active rule/prompt fragment: it
     flips ``promoted``, upserts the fragment into the ``rules`` table and
     appends it to ``rules.md`` next to the store.
   * ``kb dedupe`` merges near-duplicate entries whose cosine similarity
     exceeds ``--threshold`` (default 0.92), keeping the richer record and
     recording the merge in ``merges``.

2. As a library, so the planner can pull context before generating a plan::

       from agent_cli.kb import kb_query

       for hit in kb_query("migrate the database schema", task_type="migration", limit=3):
           print(hit.signature, hit.score)

       context = kb_query("migrate the database schema").as_prompt_context()

The task planner is wired to ``kb query``: ``planner_prompt()`` prepends the
retrieved entry's ``params`` to the prompt as a *proven configuration* block,
and records the hit so the growth/staleness numbers in ``kb stats`` stay
meaningful.

Register the group from the main entrypoint::

    from agent_cli.kb import register_kb
    register_kb(subparsers)          # argparse subparsers / click-like group
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import struct
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Sequence

__all__ = [
    "KBEntry",
    "kb_query",
    "kb_stats",
    "kb_promote",
    "kb_dedupe",
    "kb_add",
    "register_kb",
    "store_path",
    "connect",
]

VEC_DIM = 256
DEFAULT_THRESHOLD = 0.92
GROWTH_WINDOW_DAYS = 30


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------

def store_path() -> str:
    """Return the SQLite path used by the knowledge base."""
    env = os.environ.get("KB_STORE")
    if env:
        return os.path.expanduser(env)
    return os.path.join(
        os.environ.get("KB_HOME", os.path.join(os.path.expanduser("~"), ".local", "share")),
        "agent-kb",
        "kb.sqlite3",
    )


_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id           INTEGER PRIMARY KEY,
    signature    TEXT NOT NULL,
    params       TEXT NOT NULL DEFAULT '{}',
    note         TEXT NOT NULL DEFAULT '',
    tags         TEXT NOT NULL DEFAULT '',
    category     TEXT NOT NULL DEFAULT 'general',
    confidence   REAL NOT NULL DEFAULT 1.0,
    source       TEXT NOT NULL DEFAULT 'manual',
    sample_count INTEGER NOT NULL DEFAULT 0,
    hits         INTEGER NOT NULL DEFAULT 0,
    promoted     INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    last_hit_at  TEXT
);
CREATE INDEX IF NOT EXISTS entries_category_idx ON entries(category);
CREATE INDEX IF NOT EXISTS entries_last_hit_idx ON entries(last_hit_at);

CREATE TABLE IF NOT EXISTS vectors (
    id  INTEGER PRIMARY KEY,
    vec BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS rules (
    entry_id   INTEGER PRIMARY KEY,
    fragment   TEXT NOT NULL,
    target     TEXT NOT NULL DEFAULT 'rules',
    promoted_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS merges (
    id        INTEGER PRIMARY KEY,
    keeper    INTEGER NOT NULL,
    dropped   INTEGER NOT NULL,
    score     REAL NOT NULL,
    merged_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id        INTEGER PRIMARY KEY,
    task_type TEXT NOT NULL DEFAULT '',
    hit       INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""

_FTS = """
CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
    signature, note, tags, category,
    content='entries', content_rowid='id', tokenize='porter unicode61'
);
"""

_FTS_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS entries_ai AFTER INSERT ON entries BEGIN
  INSERT INTO entries_fts(rowid, signature, note, tags, category)
  VALUES (new.id, new.signature, new.note, new.tags, new.category);
END;
CREATE TRIGGER IF NOT EXISTS entries_ad AFTER DELETE ON entries BEGIN
  INSERT INTO entries_fts(entries_fts, rowid, signature, note, tags, category)
  VALUES ('delete', old.id, old.signature, old.note, old.tags, old.category);
END;
CREATE TRIGGER IF NOT EXISTS entries_au AFTER UPDATE OF signature, note, tags, category ON entries BEGIN
  INSERT INTO entries_fts(entries_fts, rowid, signature, note, tags, category)
  VALUES ('delete', old.id, old.signature, old.note, old.tags, old.category);
  INSERT INTO entries_fts(rowid, signature, note, tags, category)
  VALUES (new.id,