"""Automatic post-task knowledge capture, embedding, and retrieval.

After every task completes, a compact record of that task is serialized into
``kb/entries.jsonl`` together with a vector index at ``kb/index.faiss``.  The
record is built from ``{task_type, prompt_template, tool_calls, args,
duration_ms, token_cost, retry_count, outcome}``, and the ``task_type`` plus
prompt fields are embedded with a local embedding model.

Records are deduplicated by the hash of ``(task_type, normalized_prompt)``: a
repeated identical task updates the existing entry's ``seen_count`` and
``avg_duration_ms`` instead of creating a duplicate.  The store is capped at
``MAX_ENTRIES`` with LRU eviction (least-recently-*read* entries are dropped
first, along with their index vectors).

``KnowledgeBase.ingest(task_result)`` is the single ingestion hook and is
called from the task executor's ``finally`` block.  ``KnowledgeBase.query()``
uses the FAISS index to inject the top-``INJECT_TOP_N`` most similar prior
successes into the next task's system prompt.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

KB_DIR = Path("kb")
ENTRIES_PATH = KB_DIR / "entries.jsonl"
INDEX_PATH = KB_DIR / "index.faiss"
EMBED_MODEL = "local-all-minilm-l6-v2"
EMBED_DIM = 384
MAX_ENTRIES = 5000
INJECT_TOP_N = 3
SUMMARY_MAX_CHARS = 400

ENTRY_FIELDS: Tuple[str, ...] = (
    "task_type",
    "prompt_hash",
    "prompt_template",
    "tool_calls",
    "args",
    "duration_ms",
    "token_cost",
    "retry_count",
    "outcome",
    "seen_count",
    "avg_duration_ms",
)

# Fields that contribute to the embedding vector, in order.
EMBED_FIELDS: Tuple[str, ...] = ("task_type", "prompt_template")


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def normalize_prompt(prompt: str) -> str:
    """Collapse whitespace and case so near-identical prompts dedupe."""
    text = (prompt or "").strip().lower()
    text = re.sub(r"\s+", " ", text)
    return text


def normalize_tools(tools: Iterable[str]) -> List[str]:
    seen: "OrderedDict[str, None]" = OrderedDict()
    for tool in tools or []:
        name = str(tool).strip()
        if name:
            seen[name] = None
    return list(seen)


def truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


def hash_prompt(task_type: str, prompt: str) -> str:
    """Stable dedup key: hash of ``(task_type, normalized_prompt)``."""
    payload = f"{str(task_type or '').strip().lower()}::{normalize_prompt(prompt)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------
# Local embedding model
# --------------------------------------------------------------------------


class LocalEmbedder:
    """Local embedding model with a deterministic hashing fallback.

    Uses ``sentence-transformers`` when available; otherwise falls back to a
    feature-hashing projection so the pipeline stays runnable offline.
    """

    def __init__(self, model_name: str = EMBED_MODEL, dim: int = EMBED_DIM) -> None:
        self.model_name = model_name
        self.dim = int(dim)
        self._model: Any = None
        self._failed = False

    def _ensure_model(self) -> Any:
        if self._model is not None or self._failed:
            return self._model
        try:  # pragma: no cover - depends on environment
            from sentence_transformers import SentenceTransformer

            self._model = SentenceTransformer(self.model_name)
        except Exception:
            self._failed = True
            self._model = None
        return self._model

    def embed(self, text: str) -> List[float]:
        model = self._ensure_model()
        if model is not None:  # pragma: no cover - depends on environment
            vec = model.encode([text or ""], normalize_embeddings=True)
            return [float(x) for x in vec[0]]
        return self._hash_embed(text)

    def embed_many(self, texts: Sequence[str]) -> List[List[float]]:
        return [self.embed(t) for t in texts]

    def _hash_embed(self, text: str) -> List[float]:
        buckets = [0.0] * self.dim
        for token in re.findall(r"[a-z0-9]+", (text or "").lower()):
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            idx = int.from_bytes(digest[:4], "big") % self.dim
            sign = 1.0 if digest[4] & 1 else -1.0
            buckets[idx] += sign
        norm = math.sqrt(sum(b * b for b in buckets)) or 1.0
        return [b / norm for b in buckets]


EMBEDDER = LocalEmbedder()


# --------------------------------------------------------------------------
# FAISS index
# --------------------------------------------------------------------------


class VectorIndex:
    """Thin FAISS wrapper with an in-memory fallback."""

    def __init__(self, dim: int = EMBED_DIM, path: Optional[Path] = None) -> None:
        self.dim = int(dim)
        self.path = Path(path) if path else INDEX_PATH
        self._index: Any = None
        self._ids: List[str] = []
        self._vectors: List[List[float]] = []
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:  # pragma: no cover - depends on environment
            import faiss

            self._index = faiss.read_index(str(self.path))
        except Exception:
            self._index = None

    def add(self, key: str, vector: Sequence[float]) -> None:
        if self._index is not None:  # pragma: no cover - depends on environment
            import numpy as np

            self._index.add(np.asarray([vector], dtype="float32"))
        self._ids.append(key)
        self._v