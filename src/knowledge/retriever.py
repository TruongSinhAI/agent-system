"""Semantic knowledge retrieval for the task planner.

This module provides a `SemanticKnowledgeRetriever` that embeds an incoming
task description, performs an approximate-nearest-neighbour search over
``knowledge_base.db``, filters candidates by ``task_type`` metadata when it is
known, and returns the ranked ``KnowledgeEntry`` matches together with their
similarity scores.

It also provides:

* ``record_outcome(entry_id, success, duration_ms, tokens)`` -- updates the
  per-entry success statistics used to keep the knowledge base honest.
* ``TaskPlanner`` integration -- when the retriever returns ``k > 0`` results
  the planner prompt is augmented with a ``RELEVANT PRIOR PLAYBOOKS`` section
  and the id of the entry that informed the plan is written to the task record
  as ``kb_entry_used``.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

try:  # numpy is optional; a pure-python fallback is used when unavailable.
    import numpy as _np
except Exception:  # pragma: no cover - numpy is normally present
    _np = None


DEFAULT_DB_PATH = "knowledge_base.db"
DEFAULT_K = 3
DEFAULT_MIN_SCORE = 0.75
EMBEDDING_DIM = 384
PRIOR_PLAYBOOKS_HEADER = "RELEVANT PRIOR PLAYBOOKS"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS knowledge_entries (
    id          TEXT PRIMARY KEY,
    task_type   TEXT,
    title       TEXT NOT NULL DEFAULT '',
    body        TEXT NOT NULL DEFAULT '',
    metadata    TEXT NOT NULL DEFAULT '{}',
    embedding   BLOB NOT NULL,
    dim         INTEGER NOT NULL,
    created_at  REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_knowledge_task_type
    ON knowledge_entries(task_type);

CREATE TABLE IF NOT EXISTS knowledge_outcomes (
    entry_id         TEXT PRIMARY KEY REFERENCES knowledge_entries(id),
    uses             INTEGER NOT NULL DEFAULT 0,
    successes        INTEGER NOT NULL DEFAULT 0,
    failures         INTEGER NOT NULL DEFAULT 0,
   