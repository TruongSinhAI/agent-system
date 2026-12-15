```python
"""Knowledge entry schema, lifecycle fields, migration and maintenance jobs."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

# ---------------------------------------------------------------------------
# Lifecycle constants
# ---------------------------------------------------------------------------

CONFIDENCE_INITIAL = 1.0
CONFIDENCE_DEVIATION_DELTA = -0.10
CONFIDENCE_SUCCESS_DELTA = 0.05
CONFIDENCE_MIN = 0.0
CONFIDENCE_MAX = 1.0
STALE_THRESHOLD = 0.4


def clamp_confidence(value: float) -> float:
    """Clamp a confidence value into the inclusive range [0.0, 1.0]."""
    return max(CONFIDENCE_MIN, min(CONFIDENCE_MAX, float(value)))


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

SCHEMA_VERSION = 2

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS knowledge_entry (
    id              TEXT PRIMARY KEY,
    task_signature  TEXT NOT NULL,
    intent          TEXT NOT NULL,
    body            TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    last_seen       TEXT NOT NULL,
    confidence      REAL NOT NULL DEFAULT 1.0,
    used_count      INTEGER NOT NULL DEFAULT 0,
    success_count   INTEGER NOT NULL DEFAULT 0,
    deviation_count INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'active',
    superseded_by   TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_knowledge_entry_task_signature
    ON knowledge_entry (task_signature);

CREATE INDEX IF NOT EXISTS ix_knowledge_entry_status
    ON knowledge_entry (status);

CREATE INDEX IF NOT EXISTS ix_knowledge_entry_confidence
    ON knowledge_entry (confidence);
"""

RETRIEVAL_SQL = """
SELECT id, task_signature, intent, body, created_at, last_seen,
       confidence, used_count, success_count, deviation_count,
       status, superseded_by
FROM knowledge_entry
WHERE status = 'active'
ORDER BY confidence DESC, last_seen DESC
LIMIT ?;
"""


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------

@dataclass
class KnowledgeEntry:
    id: str
    task_signature: str
    intent: str
    body: str
    created_at: str
    last_seen: str
    confidence: float = CONFIDENCE_INITIAL
    used_count: int = 0
    success_count: int = 0
    deviation_count: int = 0
    status: str = "active"
    superseded_by: Optional[str] = None

    def record_success(self, at: Optional[str] = None) -> None:
        """A task followed this entry to success: bump counters, nudge confidence up."""
        self.used_count += 1
        self.success_count += 1
        self.confidence = clamp_confidence(self.confidence + CONFIDENCE_SUCCESS_DELTA)
        self.last_seen = at or _now()

    def record_deviation(self, at: Optional[str] = None) -> None:
        """A task deviated from this entry: bump counters, nudge confidence down."""
        self.used_count += 1
        self.deviation_count += 1
        self.confidence = clamp_confidence(self.confidence + CONFIDENCE_DEVIATION_DELTA)
        self.last_seen = at or _now()

    def mark_stale(self) -> None:
        """Stop retrieval without deleting the entry."""
        self.status = "stale"

    def supersede(self, replacement_id: str) -> None:
        self.status = "superseded"
        self.superseded_by = replacement_id


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Migration: backfill lifecycle fields onto pre-v2 entries
# ---------------------------------------------------------------------------

MIGRATION_SQL = """
ALTER TABLE knowledge_entry ADD COLUMN last_seen       TEXT;
ALTER TABLE knowledge_entry ADD COLUMN confidence     REAL NOT NULL DEFAULT 1.0;
ALTER TABLE knowledge_entry ADD COLUMN used_count     INTEGER NOT NULL DEFAULT 0;
ALTER TABLE knowledge_entry ADD COLUMN success_count  INTEGER NOT NULL DEFAULT 0;
ALTER TABLE knowledge_entry ADD COLUMN deviation_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE knowledge_entry ADD COLUMN status         TEXT NOT NULL DEFAULT 'active';
ALTER TABLE knowledge_entry ADD COLUMN superseded_by  TEXT;

UPDATE knowledge_entry
SET last_seen = created_at
WHERE last_seen IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS ux_knowledge_entry_task_signature
    ON knowledge_entry (task_signature);
"""


def migrate(conn: sqlite3.Connection) -> None:
    """Bring an existing database up to SCHEMA_VERSION.

    Adds the lifecycle columns, backfills `last_seen` from `created_at` for
    entries that predate them, and installs the uniqueness constraint on
    `task_signature` so the same intent cannot be stored twice.
    """
    conn.execute(SCHEMA_SQL)

    columns = {row[1] for row in conn.execute("PRAGMA table_info(knowledge_entry)")}
    if "confidence" not in columns:
        for statement in MIGRATION_SQL.strip().split(";"):
            statement = statement.strip()
            if statement:
                conn.execute(statement)

    conn.execute(
        "UPDATE knowledge_entry SET last_seen = created_at WHERE last_seen IS NULL"
    )
    conn.execute(
        "UPDATE knowledge_entry SET confidence = ? WHERE confidence IS NULL",
        (CONFIDENCE_INITIAL,),
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_knowledge_entry_task_signature
            ON knowledge_entry (task_signature)
        """
    )
    conn.execute(
        "INSERT OR REPLACE INTO schema_version (version) VALUES (?)",
        (SCHEMA_VERSION,),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Nightly maintenance: mark low-confidence entries stale
# ---------------------------------------------------------------------------

MARK_STALE_SQL = """
UPDATE knowledge_entry
SET status = 'stale'
WHERE status = 'active'
  AND confidence < ?;
"""


def nightly_maintenance(conn: sqlite3.Connection) -> int:
    """Mark entries with confidence below the stale threshold as `stale`.

    Stale entries are excluded from retrieval but are never deleted, so the
    history behind them survives and confidence can recover.
    """
    cursor = conn.execute(MARK_STALE_SQL, (STALE_THRESHOLD,))
    conn.commit()
    return cursor.rowcount


def retrieve(conn: sqlite3.Connection, limit: int = 20) -> list[KnowledgeEntry]:
    """Return active entries only; stale and superseded entries are excluded."""
    rows = conn.execute(RETRIEVAL_SQL, (limit,)).fetchall()
    return [
        KnowledgeEntry(
            id=r[0],
            task_signature=r[1],
            intent=r[2],
            body=r[3],
            created_at=r[4],
            last_seen=r[5],
            confidence=r[6],
            used_count=r[7],
            success_count=r[8],
            deviation_count=r[9],
            status=r[10],
            superseded_by=r[11],
        )
        for r in rows
    ]


def upsert_entry(
    conn: sqlite3.Connection,
    entry_id: str,
    task_signature: str,
    intent: str,
    body: str,
) -> KnowledgeEntry:
    """Insert or refresh an entry. Uniqueness on `task_signature` is enforced."""
    now = _now()
    conn.execute(
        """
        INSERT INTO knowledge_entry (
            id, task_signature, intent, body, created_at, last_seen,
            confidence, used_count, success_count, deviation_count,
            status, superseded_by
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 'active', NULL)
        ON CONFLICT(task_signature) DO UPDATE SET
            body      = excluded.body,
            last_seen = excluded.last_seen,
            status    = 'active'
        """,
        (entry_id, task_signature, intent, body, now, now),
    )
    conn.commit()
    rows = conn.execute(
        "SELECT id, task_signature, intent, body, created_at, last_seen, "
        "confidence, used_count, success_count, deviation_count, status, "
        "superseded_by FROM knowledge_entry WHERE task_signature