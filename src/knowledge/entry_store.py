"""Knowledge base for the agent: durable, retrievable notes stored in SQLite.

Storage
-------
``data/knowledge.db`` holds a ``knowledge`` table plus an FTS5 external-content
index (``knowledge_fts``) so that free-text queries are answered by SQLite rather
than by scanning rows in Python.

Public surface
--------------
``KnowledgeEntry``  dataclass describing one unit of knowledge.
``KnowledgeStore``  add() / search() / record_use() / decay() over the DB.

Run ``python knowledge_store.py`` to create the database and seed three starter
entries so the retrieval path is exercised from day one.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# paths
# --------------------------------------------------------------------------

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "data")
DEFAULT_DB_PATH = os.path.join(DATA_DIR, "knowledge.db")

KINDS = ("pattern", "lesson", "fact", "tool_hint")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS knowledge (
    rowid            INTEGER PRIMARY KEY,
    id               TEXT    NOT NULL UNIQUE,
    kind             TEXT    NOT NULL CHECK (kind IN ('pattern','lesson','fact','tool_hint')),
    trigger_keywords TEXT    NOT NULL DEFAULT '',
    content          TEXT    NOT NULL,
    source_task_ids  TEXT    NOT NULL DEFAULT '[]',
    confidence       REAL    NOT NULL DEFAULT 0.5,
    created_at       TEXT    NOT NULL,
    last_used_at     TEXT,
    use_count        INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_knowledge_kind ON knowledge(kind);
CREATE INDEX IF NOT EXISTS idx_knowledge_conf ON knowledge(confidence);

CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
    kind,
    trigger_keywords,
    content,
    content='knowledge',
    content_rowid='rowid',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS knowledge_ai AFTER INSERT ON knowledge BEGIN
    INSERT INTO knowledge_fts(rowid, kind, trigger_keywords, content)
    VALUES (new.rowid, new.kind, new.trigger_keywords, new.content);
END;

CREATE TRIGGER IF NOT EXISTS knowledge_ad AFTER DELETE ON knowledge BEGIN
    INSERT INTO knowledge_fts(knowledge_fts, rowid, kind, trigger_keywords, content)
    VALUES ('delete', old.rowid, old.kind, old.trigger_keywords, old.content);
END;

CREATE TRIGGER IF NOT EXISTS knowledge_au AFTER UPDATE OF kind, trigger_keywords, content
ON knowledge BEGIN
    INSERT INTO knowledge_fts(knowledge_fts, rowid, kind, trigger_keywords, content)
    VALUES ('delete', old.rowid, old.kind, old.trigger_keywords, old.content);
    INSERT INTO knowledge_fts(rowid, kind, trigger_keywords, content)
    VALUES (new.rowid, new.kind, new.trigger_keywords, new.content);
END;
"""


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _tokens(text: str) -> List[str]:
    return [t for t in re.split(r"[^0-9A-Za-z_]+", text.lower()) if len(t) > 1]


def _fts_query(query: str) -> str:
    """Turn a free-text query into a safe FTS5 MATCH expression (OR of terms)."""
    terms = _tokens(query)
    if not terms:
        return ""
    return " OR ".join('"%s"' % t.replace('"', '""') for t in terms)


# --------------------------------------------------------------------------
# entry
# --------------------------------------------------------------------------

@dataclass
class KnowledgeEntry:
    """One retrievable unit of knowledge."""

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    kind: str = "fact"                       # pattern | lesson | fact | tool_hint
    trigger_keywords: List[str] = field(default_factory=list)
    content: str = ""
    source_task_ids: List[str] = field(default_factory=list)
    confidence: float = 0.5
    created_at: str = field(default_factory=_now)
    last_used_at: Optional[str] = None
    use_count: int = 0

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError("kind must be one of %s, got %r" % (KINDS, self.kind))
        self.trigger_keywords = [str(k).strip().lower() for k in self.trigger_keywords if str(k).strip()]
        self.source_task_ids = [str(t) for t in self.source_task_ids]
        self.confidence = max(0.0, min(1.0, float(self.confidence)))

    # -- serialisation ---------------------------------------------------
    def to_row(self) -> tuple:
        return (
            self.id,
            self.kind,
            " ".join(self.trigger_keywords),
            self.content,
            json.dumps(self.source_task_ids),
            self.confidence,
            self.created_at,
            self.last_used_at,
            self.use_count,
        )

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "KnowledgeEntry":
        return cls(
            id=row["id"],
            kind=row["kind"],
            trigger_keywords=[k for k in row["trigger_keywords"].split() if k],
            content=row["content"],
            source_task_ids=json.loads(row["source_task_ids"] or "[]"),
            confidence=row["confidence"],
            created_at=row["created_at"],
            last