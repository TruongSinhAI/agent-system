```python
"""Pre-execution knowledge-base lookup hook and dispatcher wiring.

retrieve(task_text) -> ranked candidates via BM25 over `task_signature`
plus cosine similarity on a cached embedding. Returns the top 3 with
confidence scores. The dispatcher injects the stored `tool_chain` as a
'known-good plan' prefix when confidence > 0.85, otherwise it runs the
normal exploratory path when confidence < 0.5. Every task logs the chosen
branch as `kb_hit` / `kb_miss`.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

LOGGER = logging.getLogger("agent.kb")

TOKEN_RE = re.compile(r"[a-z0-9]+")
TOP_K = 3
KB_HIT_THRESHOLD = 0.85
KB_MISS_THRESHOLD = 0.5
BM25_K1 = 1.5
BM25_B = 0.75


# --------------------------------------------------------------------------
# Text / vector helpers
# --------------------------------------------------------------------------
def tokenize(text: str) -> List[str]:
    return TOKEN_RE.findall((text or "").lower())


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


# --------------------------------------------------------------------------
# BM25 index over task_signature
# --------------------------------------------------------------------------
class BM25Index:
    def __init__(self) -> None:
        self._doc_tokens: Dict[str, List[str]] = {}
        self._doc_len: Dict[str, int] = {}
        self._tf: Dict[str, Counter] = {}
        self._df: Counter = Counter()
        self._avg_len: float = 0.0

    def add(self, key: str, task_signature: str) -> None:
        tokens = tokenize(task_signature)
        tf = Counter(tokens)
        self._doc_tokens[key] = tokens
        self._doc_len[key] = len(tokens) or 1
        self._tf[key] = tf
        for term in tf:
            self._df[term] += 1
        total = sum(self._doc_len.values())
        self._avg_len = total / max(1, len(self._doc_len))

    def remove(self, key: str) -> None:
        tf = self._tf.pop(key, None)
        if tf is None:
            return
        for term in tf:
            self._df[term] -= 1
            if self._df[term] <= 0:
                del self._df[term]
        self._doc_len.pop(key, None)
        self._doc_tokens.pop(key, None)
        total = sum(self._doc_len.values())
        self._avg_len = total / max(1, len(self._doc_len))

    def scores(self, query: str) -> Dict[str, float]:
        n = len(self._doc_tokens)
        if n == 0:
            return {}
        avg = self._avg_len or 1.0
        out: Dict[str, float] = {}
        for term in set(tokenize(query)):
            df = self._df.get(term, 0)
            if df == 0:
                continue
            idf = math.log(1.0 + (n - df + 0.5) / (df + 0.5))
            for key, tf in self._tf.items():
                f = tf.get(term, 0)
                if f == 0:
                    continue
                denom = f + BM25_K1 * (1.0 - BM25_B + BM25_B * self._doc_len[key] / avg)
                out[key] = out.get(key, 0.0) + idf * (f * (BM25_K1 + 1.0)) / denom
        return out


# --------------------------------------------------------------------------
# Embedding cache
# --------------------------------------------------------------------------
class EmbeddingCache:
    """Caches task_text -> vector; falls back to a deterministic hash vector."""

    def __init__(self, dim: int = 256) -> None:
        self.dim = dim
        self._cache: Dict[str, List[float]] = {}
        self._lock = threading.Lock()

    def embed(self, text: str) -> List[float]:
        key = (text or "").strip().lower()
        with self._lock:
            if key in self._cache:
                return self._cache[key]
        vec = self._hash_vector(key)
        with self._lock:
            self._cache[key] = vec
        return vec

    def _hash_vector(self, text: str) -> List[float]:
        vec = [0.0] * self.dim
        for tok in tokenize(text):
            h = hash(tok) & 0xFFFFFFFF
            vec[h % self.dim] += 1.0
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    def invalidate(self, key: str) -> None:
        with self._lock:
            self._cache.pop((key or "").strip().lower(), None)


# --------------------------------------------------------------------------
# KB records
# --------------------------------------------------------------------------
@dataclass
class KBRecord:
    key: str
    task_signature: str
    tool_chain: List[str]
    embedding: Optional[List[float]] = None
    meta: Dict[str, object] = field(default_factory=dict)


@dataclass
class Candidate:
    key: str
    score: float
    bm25: float
    cosine: float
    tool_chain: List[str]


@dataclass
class LookupResult:
    task_text: str
    candidates: List[Candidate]
    confidence: float
    branch: str  # 'kb_hit' | 'kb_miss'


# --------------------------------------------------------------------------
# Knowledge base
# --------------------------------------------------------------------------
class KnowledgeBase:
    def __init__(self, path: Optional[Path] = None) -> None:
        self._records: Dict[str, KBRecord] = {}
        self._index = BM25Index()
        self._embeddings = EmbeddingCache()
        self._path = path
        if path is not None and Path(path).exists():
            self.load(Path(path))

    # -- persistence ------------------------------------------------------
    def load(self, path: Path) -> None:
        raw = json.loads(Path(path).read_text() or "{}")
        for key, rec in raw.items():
            self.add(
                KBRecord(
                    key=key,
                    task_signature=rec.get("task_signature", ""),
                    tool_chain=list(rec.get("tool_chain", [])),
                    embedding=rec.get("embedding"),
                    meta=rec.get("meta", {}),
                )
            )

    def save(self, path: Optional[Path] = None) -> None:
        target = Path(path or self._path or "kb.json")
        payload = {
            k: {
                "task_signature": r.task_signature,
                "tool_chain": r.tool_chain,
                "embedding": r.embedding,
                "meta": r.meta,
            }
            for k, r in self._records.items()
        }
        target.write_text(json.dumps(payload, indent=2, sort_keys=True))

    # -- mutation ---------------------------------------------------------
    def add(self, record: KBRecord) -> None:
        self._records[record.key] = record
        self._index.add(record.key, record.task_signature)
        if record.embedding is None:
            record.embedding = self._embeddings.embed(record.task_signature)

    def remove(self, key: str) -> None:
        self._records.pop(key, None)
        self._index.remove(key)
        self._embeddings.invalidate(key)

    # -- retrieval --------------------------------------------------------
    def retrieve(self, task_text: str, top_k: int = TOP_K) -> List[Candidate]:
        bm25 = self._index.scores(task_text)
        qvec = self._embeddings.embed(task_text)
        ranked: List[Candidate] = []
        for key, rec in self._records.items():
            b = bm25.get(key, 0.0)
            c = cosine(qvec, rec.embedding or self._embeddings.embed(rec.task_signature))
            ranked