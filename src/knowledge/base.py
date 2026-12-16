"""Persistent, self-improving knowledge base for TaskRunner.

This module provides three cooperating pieces:

1. ``KnowledgeBase`` -- a small, append-only JSONL store backed by
   ``data/knowledge.jsonl``.  Every record uses the schema
   ``{id, timestamp, task_type, tags[], insight, source_task_id, confidence,
   hits, last_used}``.  It exposes ``add``, ``add_episode``, ``query``,
   ``promote`` and ``decay`` and nothing else, so it can be dropped into any
   runner.

2. ``KnowledgeCaptureHook`` -- a hook object that is invoked from
   ``TaskRunner.post_run()``.  It is called at the end of *every* task
   completion (success or failure), not only on failure, so the currently
   empty knowledge base starts accumulating from the 162 daily successes.
   For every task whose ``verification_score`` is at or above
   ``CAPTURE_THRESHOLD`` (0.85) it extracts a reusable pattern
   (``task_type``, ``input signature``, ``winning approach``) and upserts it
   with a ``confidence`` weighted by the verification score; lower-scoring
   tasks are still stored, at a reduced confidence, so they can be promoted
   later.  The same hook performs the automatic episode writeback: after
   every completed task it serializes
   ``{task_id, prompt_summary, tool_calls_used, final_output_hash,
   duration_ms, token_count, success}`` into the store as a typed entry with
   ``category='episode'``.  Episodes are deduplicated on ``final_output_hash``
   (a repeat of the same output only bumps ``hits``/``last_used``) and the
   episode set is held to a rolling cap of ``EPISODE_CAP`` (5,000) with FIFO
   eviction of the oldest episode.

3. ``TaskRunner`` -- the thin runner that wires the hook in: ``pre_run`` queries
   the knowledge base and prepends the top-k entries to the prompt under a
   ``## Relevant prior patterns`` heading; ``post_run`` delegates to the capture
   hook, which unconditionally calls ``KnowledgeBase.add`` (pattern) and
   ``KnowledgeBase.add_episode`` (episode writeback).

Retrieval is TF-IDF cosine similarity over ``tags + insight`` (dependency
free), with an optional sentence-transformer embedding path when one is
installed.  ``decay()`` down-weights entries unused for 30 days.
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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "KnowledgeBase",
    "KnowledgeEntry",
    "KnowledgeHit",
    "KnowledgeCaptureHook",
    "TaskRunner",
    "DEFAULT_DB_PATH",
    "DEFAULT_KB_PATH",
    "CAPTURE_THRESHOLD",
    "EPISODE_CAP",
    "EPISODE_CATEGORY",
    "PATTERN_CATEGORY",
    "PRIOR_PATTERNS_HEADING",
]

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "kb.sqlite"
DEFAULT_KB_PATH = Path(__file__).resolve().parent / "data" / "knowledge.jsonl"

CAPTURE_THRESHOLD = 0.85
DEFAULT_TOP_K = 5
DEFAULT_MIN_SCORE = 0.75
DEFAULT_STALE_DAYS = 9

DECAY_AFTER_DAYS = 30
DECAY_FACTOR = 0.90
MIN_CONFIDENCE = 0.05
PROMOTE_STEP = 0.05
MAX_CONFIDENCE = 0.99

PATTERN_CATEGORY = "pattern"
EPISODE_CATEGORY = "episode"

# Rolling cap on stored episodes; oldest episodes are evicted FIFO past this.
EPISODE_CAP = 5_000

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    """a an and are as at be but by for from had has have if in into is it its of on
    or so that the their then there these they this to was were what