"""Persistent knowledge base backend with auto-capture.

Every completed task -- successes included, not just failures -- writes exactly
one row to a SQLite knowledge base at ``~/.system/kb.sqlite``.  Rows are keyed
on ``(task_type, normalized_intent_hash)`` so a repeat of the same kind of task
upserts in place instead of appending a duplicate.  The ``action_sequence``
column is mirrored into an FTS5 virtual table so long action traces can be
searched lexically as well as by intent hash.

Dependency-free (stdlib only, ``sqlite3`` ships with CPython).  Ranking is a
recency-weighted success count: each entry contributes
``outcome_weight * exp(-age_days / RECENCY_HALF_LIFE_DAYS)`` and the store
returns the top *k* by that score, so recent, frequently-successful playbooks
float to the top and stale ones decay away without ever being deleted.

``bootstrap_from_history()`` replays the existing 246-task run log so the KB
starts non-empty instead of at zero; it is idempotent and safe to call on every
process start.

Entry schema
------------
``id``                    int    row id (rowid alias)
``task_id``               str    id of the task that produced the entry
``task_type``             str    coarse task category (part of the key)
``normalized_intent``     str    normalized intent text (part of the key)
``normalized_intent_hash`` str   16-hex sha1 of the normalized intent (key)
``inputs_summary``        str    compact summary of the task inputs
``action_sequence``       str    ordered, newline-joined action trace (FTS5)
``outcome``               str    ``success`` | ``failure`` | ``partial``
``duration_ms``           int    wall-clock duration
``tokens_used``           int    tokens consumed
``successes``             int    times this key has been observed successful
``observations``          int    total observations for this key
``last_used_at``          float  unix timestamp of the most recent match
``created_at``            float  unix timestamp of first capture

Public API
----------
``store.record(task_id, task_type, inputs_summary, action_sequence, outcome,
               duration_ms, tokens_used)``
    Upsert one entry keyed on ``(task_type, normalized_intent_hash)``.  A repeat
    match bumps ``observations`` (and ``successes`` when the outcome is
    ``success``) and refreshes ``last_used_at`` instead of inserting.  Returns
    the stored entry as a dict.

``store.query(intent, k=3)``
    Return the top *k* prior entries ranked by recency-weighted success count.
    Exact ``normalized_intent_hash`` matches are ranked first, then FTS5 hits
    on ``action_sequence``.  Each dict carries an extra ``score`` key.

``store.bootstrap_from_history(limit=246)``
    Backfill entries from the existing task log so the KB starts non-empty.
    Idempotent.  Returns the number of rows written or updated.

``store.stats()``
    Row count, distinct keys, per-outcome counts, mean duration / tokens and
    the FTS5 row count.

``store.prune(stale_days=90)``
    Drop entries untouched for *stale_days* days.  Returns rows removed.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence

KB_PATH = os.path.expanduser("~/.system/kb.sqlite")
ROOT = os.path.dirname(os.path.abspath(__file__))
RUN_LOG_DIR = os.path.join(ROOT, "logs", "runs")
HISTORY_PATH = os.path.join(ROOT, "logs", "history.jsonl")

HISTORY_TASK_LIMIT = 246
RECENCY_HALF_LIFE_DAYS = 30.0

SUCCESS_WEIGHT = 1.0
PARTIAL_WEIGHT = 0.5
FAILURE_WEIGHT = 0.1

OUTCOME_WEIGHTS = {
    "success": SUCCESS_WEIGHT,
    "partial": PARTIAL_WEIGHT,
    "failure": FAILURE_WEIGHT,
}

_WORD_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "but", "by", "for", "from",
        "has", "have", "how", "in", "into", "is", "it", "of", "on", "or", "so",
        "that", "the", "their", "then", "there", "these", "they", "this", "to",
        "was", "were", "what", "when", "with", "would", "your",
    }
)


def _normalize_intent(text: str) -> str:
    """Lowercase, strip punctuation/stopwords and collapse whitespace."""
    words = [w for w in _WORD_RE.findall((text or "").lower()) if w not in _STOPWORDS]
    return " ".join(words)


def _intent_hash(normalized_intent: str) -> str:
    return hashlib.sha1(normalized_intent.encode("utf-8")).hexdigest()[:16]


def _as_sequence(action_sequence: Any) -> List[str]:
    if action_sequence is None:
        return []
    if isinstance(action_sequence, str):
        return [line.strip() for line in action_sequence.splitlines() if line.strip()]
    return [str(step).strip() for step in action_sequence if str(step).strip()]


def _fts_query(text: str) -> str:
    """Build a safe FTS5 MATCH expression from free text."""
    terms = [w for w in _WORD_RE.findall((text or "").lower()) if w not in _STOPWORDS]
    if not terms:
        return ""
    return " OR ".join('"%s"' % t.replace('"', '""') for t in terms[:12])


class KnowledgeStore:
    """SQLite-backed knowledge base of prior task playbooks."""

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path or KB_PATH
        parent = os