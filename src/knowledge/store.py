"""Persistent knowledge base backend with auto-capture and draft promotion.

Every completed task -- successes included, not just failures -- writes one row
to the knowledge base at ``~/.system/kb.sqlite``.  Rows are keyed on a stable
``key`` so a repeat of the same kind of task upserts in place instead of
appending a duplicate.  The ``value`` and ``tags`` columns are mirrored into an
FTS5 virtual table so long traces can be searched lexically as well as by key.

Dependency-free (stdlib only, ``sqlite3`` ships with CPython).  Ranking is a
confidence- and recency-weighted term overlap: each candidate contributes
``(overlap + tag_overlap) * (0.5 + confidence) * exp(-age_days /
RECENCY_HALF_LIFE_DAYS)`` and the store returns the top *k* by that score, so
recent, frequently-hit, high-confidence entries float to the top and stale ones
decay away without ever being deleted.

Auto-seeding
------------
The knowledge base starts empty, which makes it useless on day one.  To avoid
that, every successful task appends a trace record (task type, tool sequence,
args, duration, output hash) to ``knowledge/candidates.jsonl``.  Those drafts
accumulate from the first run and are folded into the live store by
``promote()`` / ``seed_from_candidates()``, so the store is never at 0 entries
for long.

Entry schema
------------
``id``              int    row id (rowid alias)
``key``             str    stable unique key (normalized)
``value``           str    stored payload / trace text
``tags``            str    comma-joined tag list
``source_task_id``  str    id of the task that produced the entry
``created_at``      float  unix timestamp of first capture
``hit_count``       int    times this key has been read
``last_used_at``    float  unix timestamp of the most recent read
``confidence``      float  0.0-1.0 trust score, blended on rewrite

Draft schema (``knowledge/candidates.jsonl``, one JSON object per line)
-----------------------------------------------------------------------
``id`` str, ``task_type`` str, ``tool_sequence`` list, ``args`` dict,
``duration_ms`` int, ``output_hash`` str, ``created_at`` float,
``promoted`` bool.

Public API
----------
``store.add(key, value, tags=(), source_task_id=None, confidence=0.5)``
    Upsert one entry keyed on ``key``.  A repeat match replaces ``value``,
    merges ``tags`` and blends ``confidence`` instead of inserting.  Returns
    the stored entry as a dict.

``store.get(key)``
    Exact-key lookup; bumps ``hit_count`` and ``last_used_at``.  Returns a dict
    or ``None``.

``store.search(query, tags=None, k=5)``
    Return the top *k* entries ranked by confidence/recency-weighted term and
    tag overlap.  Each dict carries an extra ``score`` key.

``store.record_trace(task_type, tool_sequence, args, duration_ms,
                     output_hash, task_id=None)``
    Append a draft trace to ``knowledge/candidates.jsonl``.  Called after every
    successful task.  Returns the draft id.

``store.promote(draft_id)``
    Fold one draft into the live store and mark it promoted.  Returns the
    stored entry, or ``None`` if the draft is unknown or already promoted.

``store.seed_from_candidates()``
    Promote every unpromoted draft.  Idempotent.  Returns rows written.

``store.stats()``
    Row count, distinct keys, mean confidence / hit count and FTS5 row count.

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
import uuid
from typing import Any, Dict, Iterable, List, Optional, Sequence

KB_PATH = os.path.expanduser("~/.system/kb.sqlite")
ROOT = os.path.dirname(os.path.abspath(__file__))
KNOWLEDGE