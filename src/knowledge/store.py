"""Persistent knowledge base backend.

Every completed task -- successes included, not just failures -- appends one
entry to an append-only JSONL log at ``knowledge/entries.jsonl`` and updates an
embedded flat vector index at ``knowledge/index.faiss``.  The index is derived
state: it can always be rebuilt from the log with ``KnowledgeStore.reindex()``.

Dependency-free (stdlib only).  Vectors are deterministic feature-hashed
bag-of-words embeddings (256 dims, L2-normalised), so no model weights are
required and the index file stays small and diffable.

Entry schema
------------
``id``           int    monotonically increasing row id
``ts``           float  unix timestamp of completion
``task_type``    str    e.g. ``refactor`` | ``bugfix`` | ``test`` | ``docs``
``query``        str    the task prompt / request that was executed
``resolution``   str    what was actually done to satisfy it
``steps``        list   ordered list of action strings
``tools_used``   list   tool names invoked during the task
``duration_ms``  int    wall-clock duration
``tokens``       int    tokens consumed
``outcome``      str    ``success`` | ``failure`` | ``partial``
``tags``         list   free-form labels
``confidence``   float  0.0..1.0 self-assessed reliability of the entry

Public API
----------
``KnowledgeStore.add(entry)``
    Append one entry (schema above; missing fields are defaulted, ``id``/``ts``
    are filled in).  Returns the stored entry.

``KnowledgeStore.search(query, k=5, filters={})``
    Cosine search over the vector index, blended with ``confidence`` and a mild
    recency prior.  ``filters`` supports ``task_type``, ``outcome``, ``tags``
    (AND), ``tools_used`` (AND) and ``since``/``until`` unix bounds.  Returns up
    to *k* dicts, each with an extra ``score`` key.

``KnowledgeStore.stats()``
    Counts by task type / outcome / tool, averages for duration and tokens,
    success rate, log size and index size.

``KnowledgeStore.prune(stale_days=90)``
    Drop entries older than *stale_days* days, rewriting log and index
    atomically.  Returns the number of entries removed.

``migrate()``
    Seed the store from the last 7 days of run logs, de-duplicated on
    ``(task_type, query)``.  Safe to call repeatedly.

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
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence

ROOT = os.path.dirname(os.path.abspath(__file__))
KNOWLEDGE_DIR = os.path.join(ROOT, "knowledge")
ENTRIES_PATH = os.path.join(KNOWLEDGE_DIR, "entries.jsonl")
INDEX_PATH = os.path.join(KNOWLEDGE_DIR, "index.faiss")
RUN_LOG_DIR = os.path.join(ROOT, "logs", "runs")

EMBED_DIM = 256
MIGRATE_WINDOW_S = 7 * 24 * 3600
INDEX_VERSION = 1

ENTRY_FIELDS = (
    "id",
    "ts",
    "task_type",
    "query",
    "resolution",
    "steps",
    "tools_used",
    "duration_ms",
    "tokens",
    "outcome",
    "tags",
    "confidence",
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> List[str]:
    words = _TOKEN_RE.findall((text or "").lower())
    out = list(words)
    out.extend(a + "_" + b for a, b in zip(words, words[1:]))
    return out


def _embed(text: str) -> List[float]:
    vec = [0.0] * EMBED_DIM
    for tok in _tokens(text):
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        slot = int.from_bytes(digest[:4], "little") % EMBED_DIM
        sign = 1.0 if digest[4] & 1 else -1.0
        vec[slot] += sign
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def _text_of(entry: Dict[str, Any]) -> str:
    return " ".join(
        [
            str(entry.get("task_type", "")),
            str(entry.get("query", "")),
            str(entry.get("resolution", "")),
            " ".join(entry.get("steps") or []),
            " ".join(entry.get("tools_used") or []),
            " ".join(entry.get("tags") or []),
        ]
    )


def _atomic_write(path: str, payload: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf