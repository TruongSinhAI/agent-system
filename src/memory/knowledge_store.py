```python
"""
knowledge/kb.py — Auto-ingestion of completed task trajectories into the knowledge base.

Design goals
------------
1. Every task that reaches a terminal state (success / failure / cancelled / timeout)
   is serialized into a compact, queryable record and ingested automatically.
2. Records are stored in SQLite (`knowledge/kb.sqlite`) with an embedding column so the
   knowledge base is both relational and vector-searchable.
3. Deduplication: incoming trajectories are compared against existing records by
   cosine similarity of the normalized intent embedding. If similarity > 0.92 the
   existing record is *reinforced* (seen_count / success_count / stats rolled up)
   instead of appended. The KB therefore converges on proven patterns rather than
   accumulating raw logs.
4. A seed routine ingests the full corpus of today's completed tasks (309) as the
   initial corpus.

Usage
-----
    from knowledge.kb import KnowledgeBase

    kb = KnowledgeBase()                      # creates knowledge/kb.sqlite on first use
    kb.ingest(task_result)                    # called automatically on terminal state
    hits = kb.recall("move the invoice to /archive", k=5)

CLI:
    python -m knowledge.kb ingest-today --limit 309
    python -m knowledge.kb recall "send the weekly report"
    python -m knowledge.kb stats
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

KB_DIR = Path(os.environ.get("KB_DIR", Path(__file__).resolve().parent))
DEFAULT_DB_PATH = KB_DIR / "kb.sqlite"

#: Cosine similarity above which two trajectories are considered "the same pattern".
DEDUP_THRESHOLD = 0.92

#: Embedding dimensionality. 384 matches all-MiniLM-L6-v2 / similar small encoders.
EMBED_DIM = int(os.environ.get("KB_EMBED_DIM", "384"))

#: Terminal states after which a trajectory is eligible for ingestion.
TERMINAL_STATES = frozenset({"success", "failed", "failure", "error", "cancelled", "timeout"})

SCHEMA_VERSION = 1


# --------------------------------------------------------------------------- #
# Embeddings
# --------------------------------------------------------------------------- #

def _tokenize(text: str) -> List[str]:
    """Cheap, dependency-free tokenizer (lowercase word-ish tokens)."""
    out: List[str] = []
    buf: List[str] = []
    for ch in text.lower():
        if ch.isalnum() or ch == "_":
            buf.append(ch)
        else:
            if buf:
                out.append("".join(buf))
                buf = []
    if buf:
        out.append("".join(buf))
    return out


def _l2_normalize(vec: Sequence[float]) -> List[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 0.0:
        return [0.0] * len(vec)
    return [v / norm for v in vec]


class HashingEmbedder:
    """Deterministic bag-of-features hashing embedder.

    This is the default so the KB works with zero external dependencies. Swap in a
    transformer encoder via ``KnowledgeBase(embedder=...)`` for semantic quality.
    """

    def __init__(self, dim: int = EMBED_DIM) -> None:
        self.dim = dim
        self.name = f"hashing-{dim}"

    def encode(self, text: str) -> List[float]:
        vec = [0.0] * self.dim
        tokens = _tokenize(text or "")
        if not tokens:
            return vec
        for i, tok in enumerate(tokens):
            h = int.from_bytes(hashlib.blake2b(tok.encode(), digest_size=8).digest(), "big")
            idx = h % self.dim
            sign = 1.0 if (h >> 63) & 1 else -1.0
            # de-emphasize position slightly so word order has weak influence
            vec[idx] += sign * (1.0 / (1.0 + 0.05 * i))
        # bigrams add a little phrase sensitivity
        for a, b in zip(tokens, tokens[1:]):
            h = int.from_bytes(hashlib.blake2b(f"{a}_{b}".encode(), digest_size=8).digest(), "big")
            vec[h % self.dim] += 0.5
        return _l2_normalize(vec)

    def encode_many(self, texts: Sequence[str]) -> List[List[float]]:
        return [self.encode(t) for t in texts]


class SentenceTransformerEmbedder:
    """Optional: uses `sentence-transformers` when installed."""

    def __init__(self, model_name: str = "all-MiniLM-L6-v2", dim: int = EMBED_DIM) -> None:
        from sentence_transformers import SentenceTransformer  # type: ignore

        self._model = SentenceTransformer(model_name)
        self.dim = dim
        self.name = model_name

    def encode(self, text: str) -> List[float]:
        v = self._model.encode(text or "", normalize_embeddings=True)
        return [float(x) for x in v]

    def encode_many(self, texts: Sequence[str]) -> List[List[float]]:
        vs = self._model.encode(list(texts), normalize_embeddings=True)
        return [[float(x) for x in v] for v in vs]


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


def _pack(vec: Sequence[float]) -> bytes:
    import struct

    return struct.pack(f"<{len(vec)}f", *vec)


def _unpack(blob: bytes) -> List[float]:
    import struct

    n = len(blob) // 4
    return list(struct.unpack(f"<{n}f", blob))


# --------------------------------------------------------------------------- #
# Record model
# --------------------------------------------------------------------------- #

@dataclass
class TrajectoryRecord:
    """Compact serialization of one completed task trajectory."""

    task_id: str
    task_type: str
    request: str
    normalized_intent: str
    plan: Dict[str, Any] = field(default_factory=dict)
    strategy: str = ""
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    verified_success: bool = False
    duration_ms: int = 0
    tokens: int = 0
    retries: int = 0
    tags: List[str] = field(default_factory=list)
    error: str = ""
    finished_at: float = field(default_factory=time.time)

    # -- rollup fields maintained by deduplication --------------------------
    seen_count: int = 1
    success_count: int = 0
    total_duration_ms: int = 0
    total_tokens: int = 0
    total_retries: int = 0

    def to_row(self) -> Dict[str, Any]:
        d = asdict(self)
        d["tags"] = json.dumps(sorted(set(self.tags)))
        d["plan"] = json.dumps(self.plan, sort_keys=True, ensure_ascii=False)
        d["tool