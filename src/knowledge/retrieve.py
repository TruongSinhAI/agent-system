"""Retrieval layer for the knowledge base.

CLI:
    python -m src.knowledge.retrieve --query "..." --top-k 5

Pipeline
--------
1. BM25 (k1/b tuned) over the concatenation of ``key`` and ``value``.
2. Character n-gram fallback when the query is short (single token) or BM25
   yields no candidates, so substring-ish queries still match.
3. Re-rank fused candidates by ``score * log(1 + hits) * recency_decay(last_used)``.
4. Every retrieval is appended to the retrieval log as
   ``{task_id, entry_id, score, ...}`` and the matched entries' ``hits``
   counters are incremented, so popularity feedback is automatic.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

DEFAULT_STORE_PATH = Path(os.environ.get("KNOWLEDGE_STORE", "knowledge.json"))
DEFAULT_LOG_PATH = Path(os.environ.get("KNOWLEDGE_LOG", "logs/retrievals.jsonl"))

BM25_K1 = 1.5
BM25_B = 0.75
KEY_FIELD_WEIGHT = 2.0  # keys are more informative than values

RECENCY_HALF_LIFE_DAYS = 14.0  # recency_decay = 0.5 ** (age_days / half_life)
RECENCY_FLOOR = 0.05

NGRAM_MIN_TOKEN_LEN = 3
NGRAM_SIZES = (2, 3)

TOKEN_RE = re.compile(r"[a-z0-9]+(?:[-_'][a-z0-9]+)*")


# --------------------------------------------------------------------------
# Tokenisation
# --------------------------------------------------------------------------


def tokenize(text: str) -> list[str]:
    """Lowercase word tokens; identifiers keep their internal separators."""
    return TOKEN_RE.findall((text or "").lower())


def char_ngrams(text: str, sizes: Sequence[int] = NGRAM_SIZES) -> set[str]:
    """Character n-grams used as a fuzzy fallback for short queries."""
    compact = re.sub(r"\s+", "", (text or "").lower())
    grams: set[str] = set()
    for n in sizes:
        if len(compact) < n:
            continue
        for i in range(len(compact) - n + 1):
            grams.add(compact[i : i + n])
    return grams


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass
class Entry:
    key: str
    value: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    tags: list[str] = field(default_factory=list)
    hits: int = 0
    created_at: float = field(default_factory=time.time)
    last_used: float | None = None

    def text(self) -> str:
        return f"{self.key} {' '.join(self.tags)} {self.value}"

    def age_days(self, now: float | None = None) -> float:
        now = now if now is not None else time.time()
        return max(0.0, (now - self.created_at) / 86400.0)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict) -> "Entry":
        return cls(
            key=str(raw.get("key", "")),
            value=str(raw.get("value", "")),
            id=str(raw.get("id") or uuid.uuid4().hex[:12]),
            tags=list(raw.get("tags") or []),
            hits=int(raw.get("hits") or 0),
            created_at=float(raw.get("created_at") or time.time()),
            last_used=raw.get("last_used"),
        )


# --------------------------------------------------------------------------
# BM25 index
# --------------------------------------------------------------------------


@dataclass
class Scored:
    entry: Entry
    score: float
    final_score: float
    source: str  # "bm25" | "ngram" | "both"


class BM25Index:
    """BM25 over key+value with a field-weighted key boost."""

    def __init__(self, entries: Sequence[Entry]) -> None:
        self.entries = list(entries)
        self.doc_len: list[int] = []
        self.tf: list[dict[str, int]] = []
        self.key_tf: list[dict[str, int]] = []
        self.df: dict[str, int] = {}
        self._build()

    def _build(self) -> None:
        total = 0
        for entry in self.entries:
            tokens = tokenize(entry.text())
            tf: dict[str, int] = {}
            for tok in tokens:
                tf[tok] = tf.get(tok, 0) + 1
            key_tf: dict[str, int] = {}
            for tok in tokenize(entry.key):
                key_tf[tok] = key_tf.get(tok, 0) + 1
            self.tf.append(tf)
            self.key_tf.append(key_tf)
            self.doc_len.append(len(tokens) or 1)
            total += len(tokens) or 1
            for tok in set(tokens):
                self.df[tok] = self.df.get(tok, 0) + 1
        self.n_docs = len(self.entries)
        self.avgdl = (total / self.n_docs) if self.n_docs else 1.0

    def _idf(self, term: str) -> float:
        df = self.df.get(term, 0)
        return math.log(1.0 + (self.n_docs - df + 0.5) / (df + 0.5))

    def score(self, query_tokens: Sequence[str], idx: int) -> float:
        tf, key_tf = self.tf[idx], self.key_tf[idx]
        norm = BM25_K1 * (1.0 - BM25_B + BM25_B * self.doc_len[idx] / self.avgdl)
        total = 0.0
        for term in query_tokens:
            f = tf.get(term, 0)
            if f:
                total += self._idf(term) * (f * (BM25_K1 + 1.0)) / (f + norm)
            kf = key_tf.get(term, 0)
            if kf:
                total += KEY_FIELD_WEIGHT * self._idf(term) * (
                    kf * (BM25_K1 + 1.0)
                ) / (kf + norm)
        return total


# --------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------


class KnowledgeStore:
    """JSON-backed store with automatic hit counting and retrieval logging."""

    def __init__(self, path: Path | str = DEFAULT_STORE_PATH) -> None:
        self.path = Path(path)
        self.entries: list[Entry] = []
        self._load()

    # -- persistence -------------------------------------------------------

    def _load(self) -> None:
        if not self.path.exists():
            self.entries = []
            return
        raw = json.loads(self.path.read_text(encoding="utf-8") or "[]")
        self.entries = [Entry.from_dict(r) for r in raw]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps([e.to_dict() for e in self.entries], indent=2, sort_keys=True