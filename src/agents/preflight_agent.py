```python
"""Preflight retrieval agent.

Runs before task execution: `PreflightAgent.retrieve(task_text, k=3)` queries the
knowledge base (BM25 + embedding hybrid, index stored in `knowledge/index.faiss`)
and injects the top-k prior successful executions as a 'similar past tasks' block
into the system prompt. Every lookup is cached to `logs/preflight.log` with a
`kb_hit: true|false` flag.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

EMBEDDING_DIM = 384
KB_INDEX_PATH = os.path.join("knowledge", "index.faiss")
PREFLIGHT_LOG_PATH = os.path.join("logs", "preflight.log")
TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokenize(text: str) -> List[str]:
    return TOKEN_RE.findall(text.lower())


@dataclass
class KBRecord:
    task_id: str
    task_text: str
    execution: str
    success: bool
    vector: List[float] = field(default_factory=list)


@dataclass
class RetrievalResult:
    task_text: str
    k: int
    records: List[KBRecord]
    kb_hit: bool
    scores: List[float]
    elapsed_ms: float


class _BM25:
    """Okapi BM25 scorer over the knowledge base corpus."""

    def __init__(self, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self.doc_len: List[int] = []
        self.tf: List[Counter] = []
        self.df: Counter = Counter()
        self.avg_len = 0.0

    def fit(self, records: Sequence[KBRecord]) -> None:
        self.doc_len, self.tf, self.df = [], [], Counter()
        for rec in records:
            toks = _tokenize(rec.task_text)
            self.doc_len.append(len(toks))
            self.tf.append(Counter(toks))
            for term in set(toks):
                self.df[term] += 1
        self.avg_len = (sum(self.doc_len) / len(self.doc_len)) if self.doc_len else 1.0

    def score(self, query: str, index: int) -> float:
        n = max(len(self.doc_len), 1)
        score = 0.0
        for term in set(_tokenize(query)):
            if term not in self.df:
                continue
            tf = self.tf[index].get(term, 0)
            idf = math.log(1 + (n - self.df[term] + 0.5) / (self.df[term] + 0.5))
            denom = tf + self.k1 * (1 - self.b + self.b * self.doc_len[index] / max(self.avg_len, 1e-9))
            score += idf * (tf * (self.k1 + 1)) / (denom + 1e-9)
        return score


class _EmbeddingIndex:
    """Thin wrapper around the on-disk FAISS index (`knowledge/index.faiss`)."""

    def __init__(self, path: str = KB_INDEX_PATH, dim: int = EMBEDDING_DIM) -> None:
        self.path = path
        self.dim = dim
        self._index = None

    def load(self):
        if self._index is not None:
            return self._index
        try:
            import faiss  # type: ignore

            self._index = faiss.read_index(self.path)
        except Exception:
            self._index = None
        return self._index

    def search(self, vector: List[float], k: int) -> List[Tuple[int, float]]:
        index = self.load()
        if index is None:
            return []
        import numpy as np  # type: ignore

        q = np.asarray([vector], dtype="float32")
        distances, ids = index.search(q, k)
        return [(int(i), float(d)) for i, d in zip(ids[0], distances[0]) if i >= 0]


class PreflightAgent:
    """Retrieves prior successful executions and augments the system prompt."""

    def __init__(
        self,
        kb_path: str = KB_INDEX_PATH,
        log_path: str = PREFLIGHT_LOG_PATH,
        hybrid_weight: float = 0.5,
    ) -> None:
        self.kb_path = kb_path
        self.log_path = log_path
        self.hybrid_weight = hybrid_weight
        self.bm25 = _BM25()
        self.embedder = _EmbeddingIndex(kb_path)
        self.records: List[KBRecord] = []
        self._log = self._build_logger()

    @staticmethod
    def _build_logger() -> logging.Logger:
        os.makedirs(os.path.dirname(PREFLIGHT_LOG_PATH) or ".", exist_ok=True)
        logger = logging.getLogger("preflight")
        if not logger.handlers:
            handler = logging.FileHandler(PREFLIGHT_LOG_PATH)
            handler.setFormatter(logging.Formatter("%(message)s"))
            logger.addHandler(handler)
            logger.propagate = False
        return logger

    def load(self, records: Sequence[KBRecord]) -> None:
        self.records = list(records)
        self.bm25.fit(self.records)

    def _hybrid(self, task_text: str, k: int) -> Tuple[List[Tuple[int, float]], bool]:
        bm25_scores = [self.bm25.score(task_text, i) for i in range(len(self.records))]
        vec_scores = [0.0] * len(self.records)
        hits = self.embedder.search(self._embed(task_text), max(k * 4, k))
        for idx, dist in hits:
            if 0 <= idx < len(vec_scores):
                vec_scores[idx] = 1.0 / (1.0 + max(dist, 0.0))

        w = self.hybrid_weight
        fused = [
            (i, (1 - w) * bm25_scores[i] + w * vec_scores[i])
            for i in range(len(self.records))
        ]
        fused.sort(key=lambda t: t[1], reverse=True)
        kb_hit = any(score > 0.0 for _, score in fused[:k])
        return fused[:k], kb_hit

    @staticmethod
    def _embed(text: str) -> List[float]:
        counts = Counter(_tokenize(text))
        vec = [0.0] * EMBEDDING_DIM
        for term, count in counts.items():
            vec[hash(term) % EMBEDDING_DIM] += float(count)
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    def retrieve(self, task_text: str, k: int = 3) -> RetrievalResult:
        started = time.perf_counter()
        ranked, kb_hit = self._hybrid(task_text, k)
        top = [self.records[i] for i, _ in ranked if self.records[i].success][:k]
        result = RetrievalResult(
            task_text=task_text,
            k=k,
            records=top,
            kb_hit=kb_hit,
            scores=[score for _, score in ranked[:k]],
            elapsed_ms=(time.perf_counter() - started) * 1000,
        )
        self._log_cache(result)
        return result

    def _log_cache(self, result: RetrievalResult) -> None:
        entry = {
            "ts": time.time(),
            "task": result.task_text[:200],
            "k": result.k,
            "kb_hit": bool(result.kb_hit),
            "returned": len(result.records),
            "elapsed_ms": round(result.elapsed_ms, 3),
        }
        self._log.info("kb_hit: %s | %s", "true" if result.kb_hit else "false", json.dumps(entry))

    def augment_system_prompt(self, system_prompt: str, result: RetrievalResult) -> str:
        if not result.records:
            return system_prompt
        lines = [f"- {rec.task_text} :: {rec.execution}" for rec in result.records]
        block = "## Similar past tasks\n" + "\n".join(lines) + "\n"
