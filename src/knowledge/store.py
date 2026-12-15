"""Persistent knowledge base.

This module implements a self-updating knowledge base that learns from every
completed task.  It is dependency-free (stdlib only): the durable store is an
append-only JSONL log at ``knowledge/entries.jsonl`` and the retrieval index is
an in-memory vector index rebuilt from that log on startup.  A legacy SQLite
backend (``~/.system/kb.sqlite`` with an FTS5 index) is retained for the
keyword search path.

Auto-capture pipeline
---------------------
Every successful task is captured by ``post_commit_hook(task_result)``, which
builds a structured entry

``{task_id, ts, category, prompt_hash, tool_calls, latency_ms, tokens,
  outcome, retry_count, verification_score}``

and appends it to ``knowledge/entries.jsonl``.  Before the entry is appended it
is compared against the in-memory vector index; if its embedding is at least
``DEDUP_THRESHOLD`` (0.92) cosine-similar to an existing entry the two runs
collapse into that entry and its ``seen_count`` counter is incremented instead
of writing a duplicate line.

``KnowledgeStore.append(entry)``
    Write one capture record to the JSONL log (and mirror it into the index).
    This is the single write path used by the task-completion hook, so the base
    grows from zero to a real corpus with no manual curation.  Returns the
    stored entry.

``KnowledgeStore.query(category, limit=DEFAULT_TOP_K)``
    Return up to *limit* entries for ``category``, ranked by
    ``verification_score`` blended with ``seen_count``.

``KnowledgeStore.top_patterns(min_count=3)``
    Group entries by ``(prompt_hash, category)`` and return every pattern seen
    at least *min_count* times, richest first.

``KnowledgeStore.add(entry)``
    Dedup-check, append (or bump ``seen_count``), and insert/update the vector.
    Returns the stored entry.

``KnowledgeStore.search(query, k=5)``
    Cosine similarity over the in-memory index, blended with ``seen_count``.
    Returns up to *k* ``(entry, score)`` pairs.

``KnowledgeStore.get(task_id)``
    Exact lookup by task id.

``KnowledgeStore.rebuild()``
    Reload the JSONL log and reconstruct the vector index (called on startup).

Legacy SQLite backend
---------------------
``KnowledgeBase`` owns the database and exposes three operations:

``KnowledgeBase.upsert(entry)``
    Insert or update one entry, keyed by ``(kind, key)``.  A repeat write for
    the same key refreshes ``value``, bumps ``hit_count`` and ``last_used_at``
    and nudges ``score`` back toward 1.0.  Returns the row id.

``KnowledgeBase.query(text, k=5)``
    Full-text search over the index, ranked by FTS5 relevance blended with the
    stored ``score``.  Matching rows have their ``hit_count``/``last_used_at``
    bumped.  Returns up to *k* dicts.

``KnowledgeBase.decay(entry_id)``
    Multiply ``score`` by ``DECAY_FACTOR`` (clamped at ``SCORE_FLOOR``) so that
    entries that stop being retrieved fade out of the ranking.

Entry schema
------------
``id``                  row id (autoincrement)
``kind``                ``task_pattern`` | ``error_fix`` | ``prompt_variant`` | ``tool_usage``
``key``                 normalized lookup key (e.g. the argument-stripped task template)
``value``               payload (JSON text: prompt, tool sequence, duration, ...)
``source_task_id``      id of the task that produced the entry
``hit_count``           number of retrievals
``last_used_at``        unix timestamp of the most recent retrieval
``score``               retrieval-weighted relevance, decays over time

Capture schema (``knowledge/entries.jsonl``)
--------------------------------------------
``task_id``             id of the completed task
``ts``                  unix timestamp of completion
``category``            one of ``CATEGORIES``
``prompt_hash``         stable hash of the normalized task template
``tool_calls``          ordered list of tool names invoked
``latency_ms``          wall-clock duration in milliseconds
``tokens``              tokens consumed
``outcome``             ``ok`` | ``error`` | ``timeout``
``retry_count``         number of retries before success
``verification_score``  0.0-1.0 self-verification of the result

Wiring
------
``post_commit_hook(task_result)`` is registered on the task executor's
post-commit hook.  Every successful task calls ``KnowledgeStore.append()`` with
a capture record keyed by the normalized task signature (the prompt template
with arguments stripped) and stores the prompt hash, the tool call sequence and
the wall-clock duration.  Before this hook existed the ~1188 daily successful
runs were discarded; they now land in the knowledge base.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

KB_DIR = Path(os.path.expanduser("~")) / ".system"
KB_PATH = KB_DIR / "kb.sqlite"

CAPTURE_DIR = Path(os.path.expanduser("~")) / ".system" / "knowledge"
CAPTURE_PATH = CAPTURE_DIR / "entries.jsonl"

DEFAULT_TOP_K = 5
DECAY_FACTOR = 0.85
SCORE_FLOOR = 0.05
SCORE_CEILING = 4.0
HIT_BOOST = 0.15

EMBED_DIM = 256
DEDUP_THRESHOLD = 0.92
SEEN_WEIGHT = 0.02
SEEN_CAP = 1.0

PATTERN_MIN_COUNT = 3

CATEGORIES = ("task_pattern", "error_fix", "prompt_variant", "tool_usage")
OUTCOMES = ("ok", "error", "timeout")

KINDS = ("task_pattern", "error_fix", "prompt_variant", "tool_usage")

ENTRY_FIELDS = (
    "id",
    "kind",
    "key",
    "value",
    "source_task_id",
    "hit_count",
    "last_used_at",
    "score",
)

CAPTURE_FIELDS = (
    "task_id",
    "ts",
    "category",
    "prompt_hash",
    "tool_calls",
    "latency_ms",
    "tokens",
    "outcome",
    "retry_count",
    "verification_score",
    "seen_count",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_entries (
    id              INTEGER PRIMARY