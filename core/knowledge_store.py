"""knowledge/base.py — persistent, SQLite-backed task knowledge base.

Every task run reads from and writes to the same store so that successful
strategies, parameters and gotchas accumulate over time.

Storage
-------
``data/knowledge.db`` (override with ``KB_DB``) holds a single table::

    entries(id, key, topic, content, source_task_id,
            confidence REAL 0-1, hits INT, last_used_ts, created_ts, tags JSON)

plus a ``meta`` table used by the migration script to record the schema
version.  ``scripts/migrate_kb_v1.py`` creates both idempotently.

Public surface
--------------
``KnowledgeStore.upsert(key, content, tags=..., confidence=...) -> Entry``
``KnowledgeStore.retrieve(query, k=5) -> list[ScoredEntry]``
``KnowledgeStore.record_hit(id) -> Entry``
``KnowledgeStore.decay(confidence=..., half_life_days=90) -> int``
``KnowledgeStore.stats() -> dict``
``get_store() -> KnowledgeStore``  (process-wide singleton)
``capture_hook(result)`` / ``install_capture_hook(dispatcher)``
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #
DB_PATH = Path(os.environ.get("KB_DB", "data/knowledge.db"))
SCHEMA_VERSION = 2
DEFAULT_HALF_LIFE_DAYS = 90.0
RECENCY_DAYS = 180.0

SCHEMA_STATEMENTS: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS entries (
        id              TEXT PRIMARY KEY,
        key             TEXT NOT NULL UNIQUE,
        topic           TEXT,
        content         TEXT NOT NULL,
        source_task_id  TEXT,
        confidence      REAL NOT NULL DEFAULT 1.0,
        hits            INT  NOT NULL DEFAULT 0,
        last_used_ts    REAL,
        created_ts      REAL NOT NULL,
        tags            JSON NOT NULL DEFAULT '[]'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_entries_key