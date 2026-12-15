```python
"""
kb_lifecycle.py — Entry lifecycle policy for the knowledge base.

Every KB entry carries:
    hit_count    : int   — number of successful retrievals
    last_hit_at  : date  — timestamp of the most recent retrieval
    status       : str   — 'new' | 'active' | 'verified' | 'stale' | 'archived'

Nightly job (`run_nightly`) applies, in order:
    1. Increment hit_count / refresh last_hit_at for entries retrieved today.
    2. Mark entries with 0 hits in the last 60 days as 'stale'.
    3. Auto-demote 'verified' entries whose most recent 20 uses contained a
       retry (retrieved-but-messy: success, but the consumer had to retry).
    4. Archive entries whose utility score falls below 0.05.

Every status change is appended to `kb_transitions` for auditability.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Iterable, Sequence

STALE_DAYS = 60
DEMOTE_WINDOW = 20
ARCHIVE_UTILITY_THRESHOLD = 0.05

STATUSES = ("new", "active", "verified", "stale", "archived")

SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_entries (
    id           TEXT PRIMARY KEY,
    body         TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'new',
    hit_count    INTEGER NOT NULL DEFAULT 0,
    last_hit_at  TEXT,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kb_uses (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id    TEXT NOT NULL REFERENCES kb_entries(id),
    used_at     TEXT NOT NULL,
    retried     INTEGER NOT NULL DEFAULT 0   -- 1 = success-but-messy
);

CREATE TABLE IF NOT EXISTS kb_transitions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id   TEXT NOT NULL,
    from_status TEXT,
    to_status  TEXT NOT NULL,
    reason     TEXT NOT NULL,
    at         TEXT NOT NULL
);
"""


@dataclass
class Entry:
    id: str
    body: str
    status: str
    hit_count: int
    last_hit_at: date | None
    created_at: date


def connect(path: str = "kb.sqlite3") -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


# --------------------------------------------------------------------------
# transitions audit log
# --------------------------------------------------------------------------

def _log_transition(
    conn: sqlite3.Connection,
    entry_id: str,
    from_status: str | None,
    to_status: str,
    reason: str,
    at: datetime,
) -> None:
    conn.execute(
        "INSERT INTO kb_transitions (entry_id, from_status, to_status, reason, at)"
        " VALUES (?, ?, ?, ?, ?)",
        (entry_id, from_status, to_status, reason, at.isoformat()),
    )


def _set_status(
    conn: sqlite3.Connection,
    entry: Entry,
    to_status: str,
    reason: str,
    at: datetime,
) -> bool:
    """Apply a status change, logging it. Returns False if unchanged."""
    if entry.status == to_status:
        return False
    conn.execute(
        "UPDATE kb_entries SET status = ? WHERE id = ?", (to_status, entry.id)
    )
    _log_transition(conn, entry.id, entry.status, to_status, reason, at)
    entry.status = to_status
    return True


# --------------------------------------------------------------------------
# retrieval
# --------------------------------------------------------------------------

def record_retrieval(
    conn: sqlite3.Connection,
    entry_id: str,
    *,
    retried: bool = False,
    at: datetime | None = None,
) -> None:
    """Log a retrieval. `retried=True` marks a success-but-messy use."""
    at = at or datetime.utcnow()
    conn.execute(
        "INSERT INTO kb_uses (entry_id, used_at, retried) VALUES (?, ?, ?)",
        (entry_id, at.isoformat(), 1 if retried else 0),
    )
    conn.execute(
        "UPDATE kb_entries SET hit_count = hit_count + 1, last_hit_at = ? WHERE id = ?",
        (at.date().isoformat(), entry_id),
    )
    # A live retrieval revives a stale entry.
    row = conn.execute(
        "SELECT status FROM kb_entries WHERE id = ?", (entry_id,)
    ).fetchone()
    if row and row["status"] == "stale":
        entry = _load(conn, entry_id)
        _set_status(conn, entry, "active", "retrieved after stale", at)


# --------------------------------------------------------------------------
# utility score
# --------------------------------------------------------------------------

def utility_score(conn: sqlite3.Connection, entry_id: str) -> float:
    """
    Utility = clean-hit rate, discounted by age.

    clean_hits / total_uses, times a recency factor that decays to 0 over
    180 days of no hits (1.0 for fresh or never-used entries).
    """
    row = conn.execute(
        "SELECT COUNT(*) AS n, SUM(retried) AS r, last_hit_at, created_at"
        " FROM kb_entries LEFT JOIN kb_uses ON kb_uses.entry_id = kb_entries.id"
        " WHERE kb_entries.id = ?",
        (entry_id,),
    ).fetchone()
    total = row["n"] or 0
    if total == 0:
        return 1.0
    retried = row["r"] or 0
    clean_rate = (total - retried) / total

    last_hit = row["last_hit_at"]
    anchor = date.fromisoformat(last_hit) if last_hit else date.fromisoformat(row["created_at"])
    age = (date.today() - anchor).days
    recency = max(0.0, 1.0 - age / 180.0)
    return round(clean_rate * recency, 4)


# --------------------------------------------------------------------------
# nightly job
# --------------------------------------------------------------------------

def _load(conn: sqlite3.Connection, entry_id: str) -> Entry:
    row = conn.execute(
        "SELECT * FROM kb_entries WHERE id = ?", (entry_id,)
    ).fetchone()
    return Entry(
        id=row["id"],
        body=row["body"],
        status=row["status"],
        hit_count=row["hit_count"],
        last_hit_at=date.fromisoformat(row["last_hit_at"]) if row["last_hit_at"] else None,
        created_at=date.fromisoformat(row["created_at"]),
    )


def _all_entries(conn: sqlite3.Connection) -> list[Entry]:
    return [_load(conn, r["id"]) for r in conn.execute("SELECT id FROM kb_entries")]


def run_nightly(conn: sqlite3.Connection, *, today: date | None = None) -> dict[str, int]:
    """Apply the full lifecycle policy. Returns counts per transition kind."""
    today = today or date.today()
    at = datetime.combine(today, datetime.min.time())
    cutoff = today - timedelta(days=STALE_DAYS)
    counts = {"stale": 0, "demoted": 0, "archived": 0}

    for entry in _all_entries(conn):
        if entry.status == "archived":
            continue

        # 2. stale: no hits in 60 days
        last = entry.last_hit_at or entry.created_at
        if entry.hit_count == 0 or last < cutoff:
            if _set_status(conn, entry, "stale", f"0 hits in {STALE_DAYS} days", at):
                counts["stale"] += 1

        # 3. auto-demote verified entries with retries in the last 20 uses
        if entry.status == "verified":
            recent = conn.execute(
                "SELECT retried FROM kb_uses WHERE entry_id = ?"
                " ORDER BY used_at DESC, id DESC LIMIT ?",
                (entry.id, DEMOTE_WINDOW),
            ).fetchall()
            if recent and any(r["retried"] for r in recent):
                if _set_status(
                    conn, entry, "active",
                    f"retry in last {DEMOTE_WINDOW} uses", at,
                ):
                    counts["demoted"] += 1

        # 4. archive on low utility
        if utility_score(conn, entry.id) < ARCHIVE_UTILITY_THRESHOLD:
            if _set_status(
                conn, entry, "archived",
