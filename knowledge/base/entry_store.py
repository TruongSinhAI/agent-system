"""Persistent, FTS5-backed knowledge base for the agent runtime.

This module implements :class:`KnowledgeEntry`, a small immutable-ish record of
durable knowledge (rules, facts, lessons, code snippets) and :class:`KnowledgeBase`,
a SQLite-backed store that keeps a normalised ``kb_entries`` table in sync with an
FTS5 virtual table (``kb_entries_fts``) for full-text search over ``key`` + ``body``.

Public surface
--------------
* ``KnowledgeBase.put(entry)``            -> upsert by ``key``
* ``KnowledgeBase.get(key)``              -> single entry (optionally touching it)
* ``KnowledgeBase.search(query, k)``      -> ranked entries (``search_scored`` for scores)
* ``KnowledgeBase.touch(id)``             -> record a hit / refresh ``last_used_at``
* ``KnowledgeBase.decay_stale()``         -> confidence decay + TTL/min-confidence pruning
* ``KnowledgeBase.upsert_from_task(id, outcome)`` -> fold a completed task into the KB

Schema DDL lives in :data:`KB_SCHEMA_V1` and is applied idempotently by
``scripts/migrate_kb_v1.py`` (which imports this module).
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

try:  # pragma: no cover - typing only
    from typing import Literal
except ImportError:  # pragma: no cover - very old Pythons
    Literal = None  # type: ignore[assignment]

__all__ = [
    "KnowledgeEntry",
    "KnowledgeBase",
    "SearchHit",
    "DecayReport",
    "KB_SCHEMA_VERSION",
    "KB_SCHEMA_V1",
    "KNOWLEDGE_KINDS",
]

LOG = logging.getLogger("agent.kb")

DAY_SECONDS: float = 86_400.0
KB_SCHEMA_VERSION: int = 1

#: Allowed values for :attr:`KnowledgeEntry.kind`.
