"""Persistent knowledge base backend with auto-capture.

Every completed task -- successes included, not just failures -- writes exactly
one ``KnowledgeEntry`` to an append-only JSONL log at
``knowledge/entries.jsonl`` and mirrors it into an embedded flat vector index at
``knowledge/index.bin``.  The index is derived state: it can always be rebuilt
from the log with ``KnowledgeStore.reindex()``.

Dependency-free (stdlib only).  Vectors are deterministic feature-hashed
bag-of-words embeddings (256 dims, L2-normalised) computed over
``task_signature + approach_taken``, so no model weights are required and the
index file stays small and diffable.  Swap ``_embed`` for a sqlite-vec / FAISS
backed sentence-embedding backend without touching the store API.

Entry schema
------------
``id``              int    monotonically increasing row id
``task_signature``  str    normalized hash of task type + sorted tool set
``prompt``          str    the task prompt / request that was executed
``approach_taken``  str    what was actually done to satisfy it
``tools_used``      list   tool names invoked during the task
``duration_ms``     int    wall-clock duration
``token_cost``      int    tokens consumed
``outcome``         str    ``success`` | ``failure`` | ``partial``
``retries``         int    retry attempts before completion
``tags``            list   free-form labels
``created_at``      float  unix timestamp of completion
``confidence``      float  0.0..1.0 self-assessed reliability of the entry

Public API
----------
``store.upsert(entry)``
    Insert or replace one entry, keyed on ``task_signature``.  Missing fields
    are defaulted, ``id`` / ``created_at`` / ``task_signature`` are filled in.
    Returns the stored entry.

``store.recall(query, k=3)``
    Cosine search over the vector index, blended with ``confidence`` and a mild
    recency prior.  ``filters`` supports ``outcome``, ``tags`` (AND),
    ``tools_used`` (AND) and ``since``/``until`` unix bounds.  Returns up to *k*
    dicts, each with an extra ``score`` key.

``store.stats()``
    Counts by outcome / tag, averages for duration, token cost and retries,
    success rate, log size and index size.

``store.prune(stale_days=90)``
    Drop entries older than *stale_days* days, rewriting log and index
    atomically.  Returns the number of entries removed.

``backfill()``
    Replay the last 7 days of task logs and upsert every distinct
    ``task_signature``, so the knowledge base is seeded immediately rather than
    starting cold.  Safe to call repeatedly.

Lifecycle wiring
----------------
``install_lifecycle_hooks(runner)`` registers ``record_completion`` on the task
runner so every finished task auto-writes exactly one entry.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import struct
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence

ROOT = os.path.dirname(os.path.abspath(__file__))
KNOWLEDGE_DIR = os.path.join(ROOT, "knowledge")
ENTRIES_PATH = os.path.join(KNOWLEDGE_DIR, "entries.jsonl")
INDEX_PATH = os.path.join(KNOWLEDGE_DIR, "index.bin")
RUN_LOG_DIR = os.path.join(ROOT, "logs", "runs")

EMBED_DIM = 256
BACKFILL_WINDOW_S = 7 * 24 * 3600
INDEX_VERSION = 1
RECENCY_HALF_LIFE_DAYS = 30.0

ENTRY_FIELDS = (
    "id",
    "task_signature",
    "prompt",
    "approach_taken",
    "tools_used",
    "duration_ms",
    "token_cost