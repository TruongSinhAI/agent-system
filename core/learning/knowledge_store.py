```python
"""Auto-capture knowledge pipeline.

Runs at the end of every task: distills what happened (intent, tools,
parameters, resolution pattern, duration) and writes it to a searchable
knowledge base. The base grows with no manual curation, and its top-3
nearest prior entries are injected into the planner prompt for new tasks.

Storage backend:
    * primary  - embedding index via sqlite-vec (or FAISS, if configured)
    * fallback - keyword/BM25-ish inverted index, always built alongside

Both indexes are kept in sync on every `add`; `search` prefers the
embedding index and degrades to the keyword index when embeddings are
unavailable (missing model, cold start, backend import failure).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_DB_PATH = os.environ.get("KB_PATH", ".agent/knowledge.db")
DEFAULT_TOP_K = 5
PLANNER_INJECT_K = 3
EMBEDDING_BACKEND = os.environ.get("KB_EMBED_BACKEND", "auto")  # auto|sqlite-vec|faiss|keyword


# --------------------------------------------------------------------------- #
# Entry model
# --------------------------------------------------------------------------- #

@dataclass
class KnowledgeEntry:
    """A single distilled record of a completed task."""

    entry_id: str
    intent: str
    tools: List[str] = field(default_factory=list)
    parameters: Dict[str, Any] = field(default_factory=dict)
    resolution_pattern: str = ""
    duration_s: float = 0.0
    outcome: str = "unknown"          # success | partial | failure
    task_type: str = "general"
    tags: Dict[str, str] = field(default_factory=dict)
    dedupe_key: str = ""
    created_at: float = field(default_factory=time.time)
    embedding: Optional[List[float]] = None

    # -- serialization ----------------------------------------------------- #

    def to_row(self) -> Dict[str, Any]:
        d = asdict(self)
        d["tools"] = json.dumps(self.tools)
        d["parameters"] = json.dumps(self.parameters, sort_keys=True, default=str)
        d["tags"] = json.dumps(self.tags, sort_keys=True)
        d["embedding"] = json.dumps(self.embedding) if self.embedding else None
        return d

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "KnowledgeEntry":
        d = dict(row)
        d["tools"] = json.loads(d.get("tools") or "[]")
        d["parameters"] = json.loads(d.get("parameters") or "{}")
        d["tags"] = json.loads(d.get("tags") or "{}")
        emb = d.get("embedding")
        d["embedding"] = json.loads(emb) if emb else None
        d.pop("vec", None)
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})

    def searchable_text(self) -> str:
        return " ".join(
            filter(None, [
                self.intent,
                self.resolution_pattern,
                self.task_type,
                self.outcome,
                " ".join(self.tools),
                " ".join(str(v) for v in self.parameters.values()),
            ])
        )


# --------------------------------------------------------------------------- #
# Normalization / hashing / embedding
# --------------------------------------------------------------------------- #

_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def normalize_intent(intent: str) -> str:
    """Lowercase, strip punctuation/whitespace, collapse synonyms."""
    text = (intent or "").strip().lower()
    text = _TOKEN_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def make_dedupe_key(intent: str) -> str:
    return hashlib.sha1(normalize_intent(intent).encode("utf-8")).hexdigest()


class Embedder:
    """Thin wrapper around a vector model; returns None when unavailable."""

    def __init__(self, model: Optional[Callable[[str], List[float]]] = None,
                 dim: int = 384):
        self._model = model
        self.dim = dim

    @property
    def available(self) -> bool:
        return self._model is not None

    def embed(self, text: str) -> Optional[List[float]]:
        if not self._model or not text:
            return None
        try:
            vec = [float(x) for x in self._model(text)]
            return vec if vec else None
        except Exception:
            return None

    @staticmethod
    def default() -> "Embedder":
        """Try to load a real embedder; fall back to a hash projection."""
        try:  # pragma: no cover - optional dependency
            import numpy as np
            from sentence_transformers import SentenceTransformer  # type: ignore

            model = SentenceTransformer("all-MiniLM-L6-v2")

            def _encode(text: str) -> List[float]:
                return model.encode([text])[0].tolist()

            return Embedder(_encode, dim=384)
        except Exception:
            return Embedder(_hash_embed, dim=128)


def _hash_embed(text: str, dim: int = 128) -> List[float]:
    """Deterministic bag-of-hashed-tokens projection (dependency-free)."""
    vec = [0.0] * dim
    for tok in _TOKEN_RE.findall((text or "").lower()):
        h = int(hashlib.md5(tok.encode()).hexdigest(), 16)
        vec[h % dim] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


# --------------------------------------------------------------------------- #
# Keyword fallback index
# --------------------------------------------------------------------------- #

class KeywordIndex:
    """Inverted index with tf weighting; used when vectors are absent."""

    def __init__(self) -> None:
        self._postings: Dict[str, set] = {}
        self._df: Counter = Counter()

    def add(self, entry_id: str, text: str) -> None:
        terms = _TOKEN_RE.findall((text or "").lower())
        if not terms:
            return
        tf = Counter(terms)
        for term in tf:
            self._postings.setdefault(term, set()).add(entry_id)
        for term in tf:
            self._df[term] += 1

    def search(self, query: str, k: int = 5) -> List[Tuple[str, float]]:
        terms = _TOKEN_RE.findall((query or "").lower())
        if not terms:
            return []
        n_docs = max(len(self._df), 1)
        scores: Counter = Counter()
        qtf = Counter(terms)
        for term, qf in qtf.items():
            ids = self._postings.get(term)
            if not ids:
                continue
            idf = 1.0 + math.log(n_docs / (1 + self._df[term]))
            for eid in ids:
                scores[eid] += qf * idf
        ranked = scores.most_common(k)
        top = ranked[0][1] if ranked else 0.0
        return [(eid, s / top if top else 0.0) for eid, s in ranked]


# --------------------------------------------------------------------------- #
# Knowledge store
# --------------------------------------------------------------------------- #

_SCHEMA = """
CREATE TABLE IF NOT EXISTS knowledge (
    entry_id           TEXT PRIMARY KEY,
    intent             TEXT NOT NULL,
    normalized_intent  TEXT NOT NULL,
    tools              TEXT NOT NULL DEFAULT '[]',
    parameters         TEXT NOT NULL DEFAULT '{}',
    resolution_pattern TEXT NOT NULL DEFAULT '',
    duration_s         REAL NOT NULL DEFAULT 0,
    outcome            TEXT NOT NULL DEFAULT 'unknown',
    task_type         