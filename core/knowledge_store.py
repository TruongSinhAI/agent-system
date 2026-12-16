"""knowledge/base.py — persistent, append-only task knowledge base.

Every task run appends to the same store so that successful strategies,
parameters and outcomes accumulate over time.  The store is a thin, typed
layer over a JSONL log plus an in-memory inverted index.

Storage
-------
``data/kb/entries.jsonl`` (override with ``KB_DIR``) is append-only: one
JSON object per line, never rewritten except by :meth:`KnowledgeStore.prune`
(which rewrites atomically via a temp file + ``os.replace``).

Entry schema::

    {
      "id":            str,   # uuid4 hex
      "ts":            float, # unix epoch seconds
      "task_type":     str,
      "trigger":       str,
      "action_taken":  str,
      "outcome":       str,
      "confidence":    float, # 0.0-1.0
      "tags":          list[str],
      "source_run_id": str | None
    }

The directory is created on first write, so a cold checkout bootstraps
without any manual step.  ``MIGRATIONS`` is a registry of
``(version, callable)`` pairs; :func:`run_migrations` applies every
migration whose version is newer than the one recorded in
``data/kb/schema.json``.  The 0-entry state is a valid migration target:
bootstrapping writes an empty log and records the current schema version,
so a fresh store never conflicts with an existing one.

Public surface
--------------
``KnowledgeStore.add(entry) -> Entry``
``KnowledgeStore.query(text, k=5) -> list[ScoredEntry]``
``KnowledgeStore.stats() -> dict``
``KnowledgeStore.prune(stale_days=90) -> int``
``run_migrations() -> int``
``get_store() -> KnowledgeStore``  (process-wide singleton)
``capture_hook(result)`` / ``install_capture_hook(dispatcher)``
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #
KB_DIR = Path(os.environ.get("KB_DIR", "data/kb"))
ENTRIES_PATH = KB_DIR / "entries.jsonl"
SCHEMA_PATH = KB_DIR / "schema.json"

SCHEMA_VERSION = 1
DEFAULT_K = 5
DEFAULT_STALE_DAYS = 90.0
PRUNE_KEEP_CONFIDENCE = 0.75  # high-confidence entries survive pruning
RECENCY_HALF_LIFE_DAYS = 180.0

ENTRY_FIELDS: Tuple[str, ...] = (
    "id",
    "ts",
    "task_type",
    "trigger",
    "action_taken",
    "outcome",
    "confidence",
    "tags",
    "source_run_id",
)

_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_STOPWORDS = frozenset(
    {"the", "a", "an", "and", "or", "of", "to", "in", "for", "on", "with", "is", "it"}
)


# --------------------------------------------------------------------------- #
# schema
# --------------------------------------------------------------------------- #
@dataclass
class Entry:
    """A single append-only knowledge record."""

    id: str
    ts: float
    task_type: str
    trigger: str
    action_taken: str
    outcome: str
    confidence: float = 1.0
    tags: List[str] = field(default_factory=list)
    source_run_id: Optional[str] = None

    @classmethod
    def coerce(cls, raw: Any) -> "Entry":
        """Build an Entry from a mapping, filling defaults for missing keys."""
        if not isinstance(raw, dict):
            raise TypeError(f"entry must be a mapping, got {type(raw).__name__}")
        tags = raw.get("tags") or []
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",") if t.strip()]
        confidence = raw.get("confidence", 1.0)
        try:
            confidence = float(confidence)
        except (TypeError, ValueError):
            confidence = 1.0
        return cls(
            id=str(raw.get("id") or uuid.uuid4().hex),
            ts=float(raw.get("ts") or time.time()),
            task_type=str(raw.get("task_type") or ""),
            trigger=str(raw.get("trigger") or ""),
            action_taken=str(raw.get("action_taken") or ""),
            outcome=str(raw.get("outcome") or ""),
            confidence=max(0.0, min(1.0, confidence)),
            tags=[str(t) for t in tags],
            source_run_id=raw.get("source_run_id"),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {k: getattr(self, k) for k in ENTRY_FIELDS}

    @property
    def age_days(self) -> float:
        return max(0.0, (time.time() - self.ts) / 86400.0)


@dataclass
class ScoredEntry:
    """An entry paired with its retrieval score."""

    entry: Entry
    score: float
    matched: List[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# inverted index
# ----------------------------------------------------------------