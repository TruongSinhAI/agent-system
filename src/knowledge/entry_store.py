"""Persistent knowledge base for the agent.

Storage
-------
``.system/kb.sqlite3``  SQLite database (WAL mode) holding the typed ``kb``
table plus an FTS5 external-content index (``kb_fts``) so full-text search is
answered by SQLite instead of a Python scan.

``.system/kb.jsonl``    Append-friendly JSONL export of the same rows, written
after every mutation, so the knowledge base can be diffed and versioned.

Schema
------
``KBEntry(id, kind, key, value, confidence, source_task_id, created_at,
last_used_at, use_count, ttl_days)`` with ``kind`` restricted to
{fact, preference, procedure, gotcha, entity} and a UNIQUE index on
``(kind, key)`` so repeated writes upsert rather than duplicate.

Public surface
--------------
``KnowledgeStore.put() / get() / search() / decay() / promote()``

Run ``python kb_store.py`` to create the database, seed a few starter entries
and exercise every retrieval path.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# paths & constants
# --------------------------------------------------------------------------

ROOT = os.path.dirname(os.path.abspath(__file__))
SYSTEM_DIR = os.path.join(ROOT, ".system")
DEFAULT_DB_PATH = os.path.join(SYSTEM_DIR, "kb.sqlite3")
DEFAULT_EXPORT_PATH = os.path.join(SYSTEM_DIR, "kb.jsonl")

KINDS = ("fact", "preference", "procedure", "gotcha", "entity")

DECAY_RATE = 0.05          # confidence lost per decay pass
IDLE_DAYS = 30             # unused for this long before decay applies
ARCHIVE_BELOW = 0.2        # confidence under which an entry is archived
DEFAULT_TTL_DAYS = 365     # 0 or None means "never expires"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb (
    rowid           INTEGER PRIMARY KEY,
    id              TEXT    NOT NULL UNIQUE,
    kind            TEXT    NOT NULL CHECK (kind IN ('fact','preference','procedure','gotcha','entity')),
    key             TEXT    NOT NULL,
    value           TEXT    NOT NULL,
    confidence      REAL    NOT NULL DEFAULT 0.5 CHECK (confidence >= 0.0 AND confidence <= 1.0),
    source_task_id  TEXT,
    created_at      TEXT    NOT NULL,
    last_used_at    TEXT,
    use_count       INTEGER NOT NULL DEFAULT 0,
    ttl_days        INTEGER,
    pinned          INTEGER NOT NULL DEFAULT 0,
    archived        INTEGER NOT NULL DEFAULT 0
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_kb_kind_key ON kb(kind, key);
CREATE INDEX IF NOT EXISTS idx_kb_conf ON kb(confidence);
CREATE INDEX IF NOT EXISTS idx_kb_archived ON kb(archived);

CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5(
    kind,
    key,
    value,
    content='kb',
    content_rowid='rowid',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS kb_ai AFTER INSERT ON kb BEGIN
    INSERT INTO kb_fts(rowid, kind, key, value)
    VALUES (new.rowid, new.kind, new.key, new.value);
END;

CREATE TRIGGER IF NOT EXISTS kb_ad AFTER DELETE ON kb BEGIN
    INSERT INTO kb_fts(kb_fts, rowid, kind, key, value)
    VALUES ('delete', old.rowid, old.kind, old.key, old.value);
END;

CREATE TRIGGER IF NOT EXISTS kb_au AFTER UPDATE OF kind, key, value
ON kb BEGIN
    INSERT INTO kb_fts(kb_fts, rowid, kind, key, value)
    VALUES ('delete', old.rowid, old.kind, old.key, old.value);
    INSERT INTO kb_fts(rowid, kind, key, value)
    VALUES (new.rowid, new.kind, new.key, new.value);
END;
"""


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _tokens(text: str) -> List[str]:
    return [t for t in re.split(r"[^0-9A-Za-z_]+", text.lower()) if len(t) > 1]


def _fts_query(query: str) -> str:
    """Turn free text into a safe FTS5 MATCH expression (OR of quoted terms)."""
    terms = _tokens(query)
    if not terms:
        return ""
    return " OR ".join('"%s"' % t.replace('"', '""') for t in terms)


# --------------------------------------------------------------------------
# entry
# --------------------------------------------------------------------------

@dataclass
class KBEntry:
    """One retrievable unit of knowledge."""

    id: str = field(default_factory=lambda: uuid.uuid