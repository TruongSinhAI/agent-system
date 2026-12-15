"""Knowledge base bootstrap and ingestion.

Implements the ``kb:bootstrap`` routine: seeds an empty knowledge base from the
last 30 days of successful task executions.

Wiring
------
1. Post-task hook (``src/agent/executor.py``)::

       from src.agent.knowledge_base import record_successful_execution

       result = run_task(task)
       if result.ok and result.verification.passed:
           record_successful_execution(result)   # never raises into the task path

2. Nightly cron (``scripts/kb_nightly_ingest.py``)::

       from src.agent.knowledge_base import nightly_ingest
       nightly_ingest()          # dedupes near-identical signatures @ cosine 0.92

   crontab: ``17 3 * * * cd /srv/agent && .venv/bin/python scripts/kb_nightly_ingest.py``
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Iterator, Mapping, Sequence

DEFAULT_DB_PATH = os.environ.get("KB_DB_PATH", "var/kb.sqlite3")
BOOTSTRAP_WINDOW_DAYS = 30
DEDUP_COSINE_THRESHOLD = 0.92
EMBEDDING_DIM = int(os.environ.get("KB_EMBEDDING_DIM", "384"))
MAX_OBSERVATIONS_PER_SIGNATURE = 32

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_WS_RE = re.compile(r"\s+")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_entries (
    id              INTEGER PRIMARY KEY,
    task_type       TEXT    NOT NULL UNIQUE,
    embedding       BLOB    NOT NULL,
    strategy_json   TEXT    NOT NULL,
    success_count   INTEGER NOT NULL DEFAULT 0,
    failure_count   INTEGER NOT NULL DEFAULT 0,
    avg_latency_ms  REAL    NOT NULL DEFAULT 0.0,
    last_used       TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_kb_entries_last_used ON kb_entries (last_used DESC);
CREATE INDEX IF NOT EXISTS