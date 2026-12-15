"""
kb_lifecycle.py — Entry lifecycle policy for the knowledge base.

Every KB entry carries:
    hit_count    : int   — number of successful retrievals
    last_hit_at  : date  — timestamp of the most recent retrieval
    confidence   : float — decayed by the scheduled decay pass
    status       : str   — 'new' | 'active' | 'verified' | 'stale' | 'archived'

Nightly job (`run_nightly`) applies, in order:
    1. Increment hit_count / refresh last_hit_at for entries retrieved today.
    2. Mark entries with 0 hits in the last 60 days as 'stale'.
    3. Auto-demote 'verified' entries whose most recent 20 uses contained a
       retry (retrieved-but-messy: success, but the consumer had to retry).
    4. Archive entries whose utility score falls below 0.05.

Scheduled decay pass (`run_decay_pass`) runs after each harvest:
    1. Entries untouched by retrieval for 30 days lose 0.1 confidence.
    2. Entries below 0.3 confidence are moved to knowledge/archive.jsonl.
    3. Entries whose observed success rate drops below 0.5 on new tasks are
       flagged 'stale' for review.

Every status change is appended to `kb_transitions` for auditability.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable, Sequence

STALE_DAYS = 60
DEMOTE_WINDOW = 20
ARCHIVE_UTILITY_THRESHOLD = 0.05

# scheduled decay pass (runs after each harvest)
DECAY_DAYS = 30
DECAY_STEP = 0.1
ARCHIVE_CONFIDENCE_FLOOR = 0.3
SUCCESS_RATE_FLOOR = 0.5
NEW_TASK_WINDOW_DAYS = 30
MIN_TASK_SAMPLES = 5
ARCHIVE_JSONL = "knowledge/archive.jsonl"

STATUSES = ("new", "active", "verified", "stale", "archived")

SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_entries (
    id           TEXT PRIMARY KEY,
    body         TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'new',
    hit_count    INTEGER NOT NULL DEFAULT 0,
    confidence   REAL NOT NULL DEFAULT 1.0,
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
    confidence: float
    last_hit_at: date | None
    created_at: date


def _migrate(conn: sqlite3.Connection) -> None:
    """