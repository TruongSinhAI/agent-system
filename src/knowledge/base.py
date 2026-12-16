"""Persistent, self-improving knowledge base for TaskRunner.

This module provides three cooperating pieces:

1. ``KnowledgeBase`` -- a small, append-only JSONL store backed by
   ``data/knowledge.jsonl``.  Every record uses the schema
   ``{id, timestamp, task_type, tags[], insight, source_task_id, confidence,
   hits, last_used}``.  It exposes ``add``, ``query``, ``promote`` and
   ``decay`` and nothing else, so it can be dropped into any runner.

2. ``KnowledgeCaptureHook`` -- a hook object that is invoked from
   ``TaskRunner.post_run()``.  It is called at the end of *every* task
   completion (success or failure), not only on failure, so the currently
   empty knowledge base starts accumulating from the 162 daily successes.
   For every task whose ``verification_score`` is at or above
   ``CAPTURE_THRESHOLD`` (0.85) it extracts a reusable pattern
   (``task_type``, ``input signature``, ``winning approach``) and upserts it
   with a ``confidence`` weighted by the verification score; lower-scoring
   tasks are still stored, at a reduced confidence, so they can be promoted
   later.

3. ``TaskRunner`` -- the thin runner that wires the hook in: ``pre_run`` queries
   the knowledge base and prepends the top-k entries to the prompt under a
   ``## Relevant prior patterns`` heading; ``post_run`` delegates to the capture
   hook, which unconditionally calls ``KnowledgeBase.add``.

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

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    """a an and are as at be but by for from had has have if in into is it its of on
    or so that the their then there these they this to was were what when which who
    will with you your""".split()
)


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #


@dataclass
class KnowledgeEntry:
    """One reusable pattern.  Field order matches the JSONL schema exactly."""

    id: str
    timestamp: float
    task_type: str
    tags: List[str]
    insight: str
    source_task_id: str
    confidence: float
    hits: int = 0
    last_used: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "timestamp": self.timestamp,
            "task_type": self.task_type,
            "tags": list(self.tags),
            "insight": self.insight,
            "source_task_id": self.source_task_id,
            "confidence": float(self.confidence),
            "hits": int(self.hits),
            "last_used": float(self.last_used),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "KnowledgeEntry":
        return cls(
            id=str(raw["id"]),
            timestamp=float(raw.get("timestamp", 0.0)),
            task_type=str(raw.get("task_type", "")),
            tags=[str(t) for t in raw.get("tags", [])],
            insight=str(raw.get("insight", "")),
            source_task_id=str(raw.get("source_task_id", "")),
            confidence=float(raw.get("confidence", 0.0)),
            hits=int(raw.get("hits", 0)),
            last_used=float(raw.get("last_used", 0.0)),
        )

    @property
    def age_days(self) -> float:
        return max(0.0, (time.time() - self.timestamp) / 86400.0)


@dataclass
class KnowledgeHit:
    """A retrieved entry plus the score it was retrieved with."""

    entry: KnowledgeEntry
    score: float

    def as_prompt_block(self) -> str:
        tags =