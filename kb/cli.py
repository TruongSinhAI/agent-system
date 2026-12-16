```python
#!/usr/bin/env python3
"""kb — a small knowledge-base CLI backed by SQLite.

Storage: kb/kb.db (created on first use, relative to the repo root).

Commands
--------
  kb add <key> <value> [--source=...] [--confidence=0-1]
  kb search <query> [--limit=5]
  kb list [--sort=hit_count]
  kb prune --stale-days=30 --min-hits=0
  kb export --format=json|md
  kb stats

Agent API
---------
  kb_lookup(query, limit=5) -> list of matching entries

The same SQLite database and query path serve both the CLI and the agent
tool, so hits recorded by one are visible to the other.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterable, Iterator, Sequence

# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

DB_PATH = os.environ.get(
    "KB_DB",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "kb", "kb.db"),
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    key         TEXT NOT NULL UNIQUE,
    value       TEXT NOT NULL,
    source      TEXT,
    confidence  REAL NOT NULL DEFAULT 1.0,
    hits        INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    last_hit_at REAL
);
CREATE INDEX IF NOT EXISTS idx_entries_key      ON entries(key);
CREATE INDEX IF NOT EXISTS idx_entries_hits     ON entries(hits DESC);
CREATE INDEX IF NOT EXISTS idx_entries_updated  ON entries(updated_at);
"""

SORT_COLUMNS = {
    "hit_count": "hits DESC, key ASC",
    "hits": "hits DESC, key ASC",
    "key": "key ASC",
    "recent": "updated_at DESC",
    "confidence": "confidence DESC, key ASC",
}


@dataclass
class Entry:
    id: int
    key: str
    value: str
    source: str | None
    confidence: float
    hits: int
    created_at: float
    updated_at: float
    last_hit_at: float | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Entry":
        return cls(
            id=row["id"],
            key=row["key"],
            value=row["value"],
            source=row["source"],
            confidence=row["confidence"],
            hits=row["hits"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            last_hit_at=row["last_hit_at"],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "value": self.value,
            "source": self.source,
            "confidence": self.confidence,
            "hits": self.hits,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_hit_at": self.last_hit_at,
        }


def _ensure_dir(path: str) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)


@contextmanager
def connect(path: str = DB_PATH) -> Iterator[sqlite3.Connection]:
    _ensure_dir(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Core operations (shared by CLI and agent tool)
# --------------------------------------------------------------------------


def add(
    key: str,
    value: str,
    source: str | None = None,
    confidence: float = 1.0,
    path: str = DB_PATH,
) -> Entry:
    """Insert or update an entry. Confidence is clamped to [0, 1]."""
    if not key or not key.strip():
        raise ValueError("key must be non-empty")
    if not 0.0 <= confidence <= 1.0:
        raise ValueError("confidence must be between 0 and 1")
    now = time.time()
    key = key.strip()
    with connect(path) as conn:
        conn.execute(
            """
            INSERT INTO entries (key, value, source, confidence, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value      = excluded.value,
                source     = COALESCE(excluded.source, entries.source),
                confidence = excluded.confidence,
                updated_at = excluded.updated_at
            """,
            (key, value, source, confidence, now, now),
        )
        row = conn.execute("SELECT * FROM entries WHERE key = ?", (key,)).fetchone()
    return Entry.from_row(row)


def _tokens(query: str) -> list[str]:
    return [t for t in re.split(r"\W+", query.lower()) if t]


def search(
    query: str,
    limit: int = 5,
    path: str = DB_PATH,
    record_hit: bool = True,
) -> list[Entry]:
    """Rank entries by token overlap in key/value, then hits, then confidence."""
    limit = max(1, int(limit))
    terms = _tokens(query)
    with connect(path) as conn:
        if terms:
            clauses, params = [], []
            for t in terms:
                like = f"%{t}%"
                clauses.append("(lower(key) LIKE ? OR lower(value) LIKE ?)")
                params.extend([like, like])
            where = " AND ".join(clauses)
            rows = conn.execute(
                f"""
                SELECT *, (
                    (length(key) - length(replace(lower(key), ?, ''))) * 3
                ) AS score
                FROM entries WHERE {where}
                ORDER BY score DESC, hits DESC, confidence DESC, key ASC
                LIMIT ?
                """,
                [terms[0], *params, limit],
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM entries ORDER BY hits DESC, key ASC LIMIT ?", (limit,)
            ).fetchall()

        if record_hit and rows:
            now = time.time()
            conn.executemany(
                "UPDATE entries SET hits = hits + 1, last_hit_at = ? WHERE id = ?",
                [(now, r["id"]) for r in rows],
            )
    return [Entry.from_row(r) for r in rows]


def lookup(
    query: str,
    limit: int = 5,
    path: str = DB_PATH,
) -> list[dict[str, Any]]:
    """Agent-facing API. Same ranking path as `kb search`."""
    return [e.to_dict() for e in search(query, limit=limit, path=path)]


def kb_lookup(query: str, limit: int = 5) -> list[dict[str, Any]]:
    """Tool exposed to agents: look up knowledge-base entries."""
    return lookup(query, limit=limit)


def list_entries(
    sort: str = "hit_count",
    limit: int | None = None,
    path: str = DB_PATH,
) -> list[Entry]:
    order = SORT_COLUMNS.get(sort)
    if order is None:
        raise ValueError(f"unknown sort {sort!r}; expected one of {sorted(SORT_COLUMNS)}")
    sql = f"SELECT * FROM entries ORDER BY {order}"
    if limit:
        sql += " LIMIT ?"
        with connect(path) as conn:
            rows = conn.execute(sql, (limit,)).fetchall()
    else:
        with connect(path) as conn:
            rows = conn.execute(sql).fetchall()
    return [Entry.from_row(r) for r in rows]


def prune(
    stale_days: int = 30,
    min_hits: int = 0,
    path: str = DB_PATH,
    dry_run: bool = False,
) -> list[str]:
    """Delete entries untouched for `stale_days` with fewer than `min_hits` hits."""
    cutoff = time.time() - max(0, stale_days) * 86400
    with connect(path) as conn:
        rows = conn.execute(
            """
            SELECT key