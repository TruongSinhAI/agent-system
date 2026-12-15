```python
"""Knowledge recall: BM25 + embedding hybrid search, prompt injection, telemetry.

Adds:
  recall(query, k=5)        -- hybrid BM25 + dense retrieval over
                               data/knowledge/entries.json, top-k above a 0.35
                               relevance floor.
  build_task_prompt(...)    -- prepends a `## Prior art` block to the task
                               planner prompt containing only recalled entries.
  log_injected_entries(...) -- records injected entry IDs per task on the
                               telemetry record so `kb stats` can report hit
                               rate and per-entry usefulness.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

KNOWLEDGE_PATH = Path("data/knowledge/entries.json")
RELEVANCE_FLOOR = 0.35
DEFAULT_K = 5
BM25_K1 = 1.5
BM25_B = 0.75
EMBEDDING_WEIGHT = 0.5

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    """a an and are as at be but by for from had has have if in into is it its
    of on or so that the their then there these they this to was were what when
    which who will with you your""".split()
)


# --------------------------------------------------------------------------
# Tokenisation / BM25
# --------------------------------------------------------------------------
def tokenize(text: str) -> List[str]:
    return [t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOPWORDS]


@dataclass
class Entry:
    id: str
    title: str
    body: str
    tags: List[str] = field(default_factory=list)
    embedding: Optional[List[float]] = None
    tokens: List[str] = field(default_factory=list)

    @property
    def searchable(self) -> str:
        return " ".join([self.title, self.body, " ".join(self.tags)])


class KnowledgeBase:
    """Lazy loader for data/knowledge/entries.json with BM25 statistics."""

    def __init__(self, path: Path = KNOWLEDGE_PATH) -> None:
        self.path = path
        self.entries: List[Entry] = []
        self._by_id: Dict[str, Entry] = {}
        self._df: Counter = Counter()
        self._avg_len: float = 0.0
        self._loaded = False

    def load(self) -> "KnowledgeBase":
        if self._loaded:
            return self
        self._loaded = True
        if not self.path.exists():
            return self
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        rows = raw.get("entries", raw) if isinstance(raw, dict) else raw
        for row in rows or []:
            entry = Entry(
                id=str(row.get("id")),
                title=row.get("title", "") or "",
                body=row.get("body", "") or "",
                tags=list(row.get("tags") or []),
                embedding=row.get("embedding"),
            )
            entry.tokens = tokenize(entry.searchable)
            self.entries.append(entry)
            self._by_id[entry.id] = entry
            self._df.update(set(entry.tokens))
        total = sum(len(e.tokens) for e in self.entries)
        self._avg_len = (total / len(self.entries)) if self.entries else 0.0
        return self

    def idf(self, term: str) -> float:
        n = len(self.entries) or 1
        df = self._df.get(term, 0)
        return math.log(1.0 + (n - df + 0.5) / (df + 0.5))

    def bm25(self, entry: Entry, query_terms: Sequence[str]) -> float:
        if not entry.tokens:
            return 0.0
        tf = Counter(entry.tokens)
        length = len(entry.tokens)
        avg = self._avg_len or 1.0
        score = 0.0
        for term in query_terms:
            f = tf.get(term, 0)
            if not f:
                continue
            score += self.idf(term) * (f * (BM25_K1 + 1.0)) / (
                f + BM25_K1 * (1.0 - BM25_B + BM25_B * length / avg)
            )
        return score


_KB: Optional[KnowledgeBase] = None


def knowledge_base() -> KnowledgeBase:
    global _KB
    if _KB is None:
        _KB = KnowledgeBase().load()
    return _KB


# --------------------------------------------------------------------------
# Embedding similarity
# --------------------------------------------------------------------------
def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if not na or not nb:
        return 0.0
    return dot / (na * nb)


def embed(query: str) -> Optional[List[float]]:
    """Embed the query. Uses a pluggable encoder when available."""
    encoder = os.environ.get("KB_EMBEDDER")
    if encoder:
        try:
            import importlib

            mod = importlib.import_module(encoder)
            return list(mod.encode(query))
        except Exception:
            pass
    # Deterministic hashed bag-of-words fallback so the hybrid path is exercised.
    dims = 256
    vec = [0.0] * dims
    for term in tokenize(query):
        vec[hash(term) % dims] += 1.0
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec] if norm else None


# --------------------------------------------------------------------------
# Hybrid search
# --------------------------------------------------------------------------
@dataclass
class RecallHit:
    entry: Entry
    score: float
    bm25: float
    dense: float


def recall(query: str, k: int = DEFAULT_K, floor: float = RELEVANCE_FLOOR) -> List[RecallHit]:
    """Hybrid BM25 + embedding search; returns top-k above the relevance floor."""
    kb = knowledge_base()
    if not kb.entries or not query.strip():
        return []

    query_terms = tokenize(query)
    qvec = embed(query)

    hits: List[RecallHit] = []
    bm25_scores: Dict[str, float] = {}
    dense_scores: Dict[str, float] = {}

    for entry in kb.entries:
        b = kb.bm25(entry, query_terms)
        bm25_scores[entry.id] = b
        d = _cosine(qvec, entry.embedding) if entry.embedding and qvec else 0.0
        dense_scores[entry.id] = d

    b_max = max(bm25_scores.values()) if bm25_scores else 0.0
    d_max = max(dense_scores.values()) if dense_scores else 0.0

    for entry in kb.entries:
        b_norm = (bm25_scores[entry.id] / b_max) if b_max > 0 else 0.0
        d_norm = (dense_scores[entry.id] / d_max) if d_max > 0 else 0.0
        score = (1.0 - EMBEDDING_WEIGHT) * b_norm + EMBEDDING_WEIGHT * d_norm
        if score < floor:
            continue
        hits.append(
            RecallHit(entry=entry, score=score, bm25=bm25_scores[entry.id], dense=dense_scores[entry.id])
        )

    hits.sort(key=lambda h: h.score, reverse=True)
    return hits[: max(0, k)]


# --------------------------------------------------------------------------
# Prompt injection
# --------------------------------------------------------------------------
PRIOR_ART_INSTRUCTION = (
    "If a prior art entry applies, follow it; if it conflicts with the current "
    "task, note the conflict and continue."
)


def render_prior_art(hits: Sequence[RecallHit]) -> str:
    lines = ["## Prior art", ""]
    for hit in hits:
        e = hit.entry
        lines.append(f"- [{e.id}] {e.title}: {e.body.strip()}")
    lines.append("")
    lines.append(PRIOR_ART_INSTRUCTION)
    lines.append("")
    return "\n".join(lines)


def build_task_prompt(task: str, k: int