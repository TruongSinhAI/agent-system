```python
"""Hybrid recall (BM25 + vector) for the agent knowledge store.

Adds a `recall` CLI command and a bootstrap hook that injects the top-N
matching knowledge entries into the agent system prompt as a
`## Prior Art` block before planning begins.

    recall <query> [--kind all|procedure|entity|heuristic] [--limit 5]

"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "KINDS",
    "KnowledgeEntry",
    "HybridRetriever",
    "recall_command",
    "prior_art_block",
    "inject_prior_art",
    "register_recall_command",
]


KINDS: Tuple[str, ...] = ("procedure", "entity", "heuristic")
KIND_CHOICES: Tuple[str, ...] = ("all",) + KINDS

DEFAULT_LIMIT = 5
PRIOR_ART_LIMIT = 3
BM25_K1 = 1.5
BM25_B = 0.75
VECTOR_WEIGHT = 0.5  # blend: (1 - w) * bm25_norm + w * cosine


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass
class KnowledgeEntry:
    """One record in the knowledge store."""

    entry_id: str
    kind: str  # procedure | entity | heuristic
    title: str
    body: str
    source_task_id: str
    hit_count: int = 0
    confidence: float = 0.0
    tags: Sequence[str] = field(default_factory=tuple)
    metadata: Dict[str, object] = field(default_factory=dict)

    def searchable_text(self) -> str:
        return " ".join((self.title, self.body, " ".join(self.tags)))

    def to_record(self, score: float, breakdown: Optional[Dict[str, float]] = None) -> Dict[str, object]:
        record = {
            "entry_id": self.entry_id,
            "kind": self.kind,
            "title": self.title,
            "source_task_id": self.source_task_id,
            "hit_count": self.hit_count,
            "confidence": round(float(self.confidence), 4),
            "score": round(float(score), 4),
        }
        if breakdown:
            record["score_breakdown"] = {k: round(float(v), 4) for k, v in breakdown.items()}
        return record


# --------------------------------------------------------------------------
# Tokenisation / vector helpers
# --------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-z0-9]+")

# A tiny static embedding basis so that vector similarity is deterministic and
# dependency-free.  Swap `_embed` for a real model when one is available.
_EMBED_VOCAB: List[str] = [
    "add", "agent", "algorithm", "api", "apply", "arg", "auth", "avoid",
    "bug", "build", "cache", "check", "config", "connect", "create",
    "data", "debug", "delete", "deploy", "diagnose", "doc", "error",
    "example", "fail", "feature", "file", "fix", "flow", "function",
    "git", "goal", "handle", "http", "implement", "index", "input",
    "issue", "knowledge", "learn", "limit", "list", "load", "log",
    "memory", "merge", "model", "module", "note", "output", "parse",
    "pattern", "perform", "plan", "prefix", "procedure", "prompt",
    "query", "read", "recall", "recover", "reduce", "refactor",
    "retrieval", "retry", "review", "run", "safe", "schema", "search",
    "security", "service", "setup", "skill", "solve", "source", "store",
    "summary", "system", "task", "test", "token", "tool", "trace",
    "unit", "update", "use", "validate", "vector", "verify", "write",
]
_EMBED_INDEX: Dict[str, int] = {t: i for i, t in enumerate(_EMBED_VOCAB)}
_EMBED_DIM = len(_EMBED_VOCAB) + 1


def tokenize(text: str) -> List[str]:
    return _TOKEN_RE.findall(text.lower())


def _embed(text: str) -> List[float]:
    """Bag-of-terms projection onto a fixed basis, L2-normalised."""
    vec = [0.0] * _EMBED_DIM
    for token in tokenize(text):
        idx = _EMBED_INDEX.get(token)
        vec[idx if idx is not None else 0] += 1.0
    norm = math.sqrt(sum(v * v for v in vec))
    if norm:
        vec = [v / norm for v in vec]
    return vec


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


# --------------------------------------------------------------------------
# Retriever
# --------------------------------------------------------------------------


class HybridRetriever:
    """BM25 + dense-vector hybrid retrieval over a list of entries."""

    def __init__(self, entries: Iterable[KnowledgeEntry]) -> None:
        self._entries: List[KnowledgeEntry] = list(entries)
        self._docs: List[List[str]] = [tokenize(e.searchable_text()) for e in self._entries]
        self._vectors: List[List[float]] = [_embed(e.searchable_text()) for e in self._entries]
        self._df: Counter = Counter()
        self._doc_len: List[int] = []
        for doc in self._docs:
            self._doc_len.append(len(doc))
            self._df.update(set(doc))
        self._avg_len: float = (
            sum(self._doc_len) / len(self._doc_len) if self._doc_len else 0.0
        )

    # -- BM25 -------------------------------------------------------------

    def _idf(self, term: str) -> float:
        n = len(self._entries)
        df = self._df.get(term, 0)
        return math.log(1.0 + (n - df + 0.5) / (df + 0.5))

    def bm25_scores(self, query_tokens: Sequence[str]) -> List[float]:
        scores = [0.0] * len(self._entries)
        if not self._entries or not self._avg_len:
            return scores
        for term in query_tokens:
            idf = self._idf(term)
            if idf <= 0:
                continue
            for i, doc in enumerate(self._docs):
                tf = doc.count(term)
                if not tf:
                    continue
                denom = tf + BM25_K1 * (
                    1 - BM25_B + BM25_B * self._doc_len[i] / self._avg_len
                )
                scores[i] += idf * (tf * (BM25_K1 + 1)) / denom
        return scores

    # -- Hybrid ------------------------------------------------------------

    def search(
        self,
        query: str,
        kind: str = "all",
        limit: int = DEFAULT_LIMIT,
    ) -> List[Tuple[KnowledgeEntry, float, Dict[str, float]]]:
        if kind not in KIND_CHOICES:
            raise ValueError(f"unknown kind {kind!r}; expected one of {', '.join(KIND_CHOICES)}")
        if limit < 1:
            raise ValueError("limit must be >= 1")

        query_tokens = tokenize(query)
        if not query_tokens:
            return []

        bm25 = self.bm25_scores(query_tokens)
        qvec = _embed(query)
        cosine = [_cosine(qvec, v) for v in self._vectors]

        bm25_max = max(bm25) if bm25 else 0.0
        cos_max = max(cosine) if cosine else 0.0

        ranked: List[Tuple[KnowledgeEntry, float, Dict[str, float]]] = []
        for i, entry in enumerate(self._entries):
            if kind != "all" and entry.kind !=