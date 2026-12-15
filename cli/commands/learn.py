#!/usr/bin/env python3
"""`learn` CLI subcommand suite.

Subcommands
-----------
learn report                       Print knowledge-base growth, top-10 recurring
                                   task types, avg steps/duration per type, and
                                   the redundancy rate.
learn promote <entry_id>           Mark a record as canonical and bump its
                                   retrieval weight.
learn prune --older-than 30d --unused
                                   Archive records with zero retrievals in the
                                   window.
learn export --format md           Render the base into KNOWLEDGE.md for
                                   human review.
agent learn [--days 7] [--min-frequency 3] [--dry-run] [--apply] [--promote]
                                   Cluster records by prompt_hash + tool-call
                                   signature and emit candidate knowledge
                                   entries for patterns seen >= 3 times.

`learn report` is also wired into the daily cron so the operator receives a
one-line digest, e.g.:  'KB +42 entries, 3 new task types, 7 pruned'.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

DEFAULT_DB = os.environ.get("LEARN_DB", ".learn/knowledge.db")
DEFAULT_EXPORT = os.environ.get("LEARN_EXPORT", "KNOWLEDGE.md")
PROMOTE_WEIGHT_BUMP = 0.25
TOP_N_TYPES = 10

CANDIDATE_MIN_FREQUENCY = 3
PROMOTE_SUCCESS_RATE = 0.95
PROMOTE_MIN_OCCURRENCES = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id            TEXT PRIMARY KEY,
    task_type     TEXT NOT NULL,
    steps         INTEGER NOT NULL DEFAULT 0,
    duration_s    REAL    NOT NULL DEFAULT 0,
    retrievals    INTEGER NOT NULL DEFAULT 0,
    weight        REAL    NOT NULL DEFAULT 1.0,
    canonical     INTEGER NOT NULL DEFAULT 0,
    archived      INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT    NOT NULL,
    last_used_at  TEXT,
    summary       TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_records_task_type ON records(task