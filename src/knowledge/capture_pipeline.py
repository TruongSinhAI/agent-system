```python
"""Automated knowledge capture loop.

Seeds and maintains the project knowledge base (KB) by harvesting reusable
knowledge from three trigger points:

1. ``TASK_COMPLETE``  -- when a task finishes with ``quality_score >= 85`` we
   extract a ``pattern`` entry (task class, approach taken, key steps, and the
   resulting artifact path).
2. ``RETRY``          -- on any retry / self-correction we extract an
   ``anti-pattern`` entry (what was tried, why it was corrected).
3. ``USER_CORRECTION``-- on an explicit user correction we extract a
   ``preference`` entry.

Every entry is persisted as a single JSON object per line in
``data/kb/entries.jsonl`` with the schema::

    {
      "id": "<uuid4 hex>",
      "kind": "pattern" | "anti-pattern" | "preference",
      "task_class": "<free-form task classification>",
      "content": "<human readable knowledge payload>",
      "source_task_id": "<id of the task that produced this entry>",
      "embedding": [<float>, ...],
      "hit_count": 0,
      "created_at": "<ISO-8601 UTC timestamp>"
    }

A vector index is maintained alongside the store:

* ``data/kb/index.faiss`` -- FAISS ``IndexFlatIP`` over L2-normalised vectors
  when ``faiss`` is importable.
* ``data/kb/index.db``    -- ``sqlite-vec`` virtual table when the
  ``sqlite_vec`` extension is available (used automatically when FAISS is not).
* ``data/kb/index.npz``   -- last-resort dense-matrix fallback so that search
  never becomes unavailable.

CLI::

    python -m knowledge_capture kb add --kind pattern --task-class X ...
    python -m knowledge_capture kb search "query" [--kind pattern] [--limit 5]
    python -m knowledge_capture kb stats
    python -m knowledge_capture kb prune --stale 30d
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Optional dependency probes
# --------------------------------------------------------------------------- #

try:  # pragma: no cover - environment dependent
    import numpy as np

    _HAVE_NUMPY = True
except Exception:  # pragma: no cover
    np = None  # type: ignore
    _HAVE_NUMPY = False

try:  # pragma: no cover - environment dependent
    import faiss  # type: ignore

    _HAVE_FAISS = True
except Exception:  # pragma: no cover
    faiss = None  # type: ignore
    _HAVE_FAISS = False

try:  # pragma: no cover - environment dependent
    import sqlite_vec  # type: ignore

    _HAVE_SQLITE_VEC = True
except Exception:  # pragma: no cover
    sqlite_vec = None  # type: ignore
    _HAVE_SQLITE_VEC = False

try:  # pragma: no cover - environment dependent
    from sentence_transformers import SentenceTransformer  # type: ignore

    _HAVE_SBERT = True
except Exception:  # pragma: no cover
    SentenceTransformer = None  # type: ignore
    _HAVE_SBERT = False


# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

DEFAULT_KB_DIR = Path(os.environ.get("KB_DIR", "data/kb"))
ENTRIES_FILENAME = "entries.jsonl"
FAISS_INDEX_FILENAME = "index.faiss"
SQLITE_VEC_INDEX_FILENAME = "index.db"
NUMPY_INDEX_FILENAME = "index.npz"

QUALITY_SCORE_THRESHOLD = 85.0
DEFAULT_EMBEDDING_DIM = 384
DEFAULT_PRUNE_STALE = "30d"


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class KBError(RuntimeError):
    """Base error for knowledge-base operations."""


class EntryNotFound(KBError):
    """Raised when a requested entry id does not exist."""


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utcnow().replace(microsecond=0).isoformat()


def parse_duration(text: str) -> timedelta:
    """Parse a compact staleness duration such as ``30d``, ``12h``, ``4w``."""

    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*", text, re.IGNORECASE)
    if not match:
        raise ValueError(f"cannot parse duration: {text!r}")
    value = float(match.group(1))
    unit = match.group(2).lower()
    factors = {
        "s": timedelta(seconds=value),
        "m": timedelta(minutes=value),
        "h": timedelta(hours=value),
        "d": timedelta(days=value),
        "w": timedelta(weeks=value),
    }
    return factors[unit]


def parse_iso(ts: str) -> datetime:
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError as exc:  # pragma: no cover - defensive
        raise KBError(f"invalid timestamp: {ts!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _l2_normalize(vec: Sequence[float]) -> List[float]:
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


# --------------------------------------------------------------------------- #
# Embeddings
# --------------------------------------------------------------------------- #


class HashingEmbedder:
    """Deterministic, dependency-free embedding fallback.

    Produces a stable bag-of-hashed-tokens vector.  It is not semantic, but it
    keeps the pipeline functional (and testable) when no transformer backend is
    installed.
    """

    def __init__(self, dim: int = DEFAULT_EMBEDDING_DIM) -> None:
        self.dim = dim
        self.model_name = f"hashing-{dim}"

    def encode(self, texts: Sequence[str]) -> List[List[float]]:
        return [_ _embed_hashing(t, self.dim) for t in texts]  # type: ignore[name-defined]


def _embed_hashing(text: str, dim: int) -> List[float]:
    tokens = re.findall(r"[a-zA-Z0-9_]+", text.lower())
    vec = [0.0] * dim
    for token in tokens:
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        slot = int.from_bytes(digest[:4], "big") % dim
        sign = 1.0 if digest[4] % 2 == 0 else -1.0
        vec[slot] += sign
    # Substring n-grams improve recall for near-duplicate phrasings.
    compact = "".join(tokens)
    for i in range(len(compact) - 2):
        gram = compact[i : i + 3]
        digest = hashlib.blake2b(gram.encode("utf-8"), digest_size=8).digest()
        slot = int.from_bytes(digest[:4], "big") % dim
        vec[slot] += 0.35
    return _l2_normalize(vec)


class Embedder:
    """Thin wrapper selecting the best available embedding backend."""

    def __init__(self, dim: int = DEFAULT_EMBEDDING_DIM, model_name: Optional[str] = None) -> None:
        self.dim = dim
        self._model: Any = None
        self._model_name = model_name
        self._backend = "hashing"
        if _HAVE_SBERT and model_name:
           