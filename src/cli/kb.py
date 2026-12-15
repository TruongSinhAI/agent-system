```python
#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base built on a JSONL store
(`knowledge/entries.jsonl`).

Command groups
--------------
kb search <query> [--k 5] [--category X]
    BM25 retrieval over the entry corpus, optionally blended with a
    lightweight embedding similarity score (hybrid retrieval).

kb add <category> --text "..."
    Append a new entry.

kb promote <entry_id> --confidence 0.9
    Bump the confidence of an existing entry.

kb prune --below-confidence 0.3 --older-than 30d
    Remove weak and/or stale entries.

kb stats
    Print a formatted table: entry count, hit rate, top categories.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

KB_DIR = os.environ.get(
    "KB_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "knowledge")
)
ENTRIES_PATH = os.environ.get("KB_ENTRIES", os.path.join(KB_DIR, "entries.jsonl"))
META_PATH = os.environ.get("KB_META", os.path.join(KB_DIR, "meta.json"))

# BM25 tuning
BM25_K1 = 1.5
BM25_B = 0.75

# Hybrid blend: score = (1 - W) * bm25_norm + W * embedding_sim
HYBRID_EMBEDDING_WEIGHT = 0.35

EMBEDDING_DIM = 64

TOKEN_RE = re.compile(r"[a-z0-9]+", re.UNICODE)
STOPWORDS = frozenset(
    """a an the and or but if then else of to in on for with without by from at as is
    are was were be been being it its this that these those i you he she we they me my
    your our their do does did not no so very can could should would will just""".split()
)


def tokenize(text: str) -> List[str]:
    return [t for t in TOKEN_RE.findall((text or "").lower()) if t not in STOPWORDS]


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def parse_iso(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def parse_duration(spec: str) -> timedelta:
    """Parse '30d', '12h', '45m', '2w', '7' (days)."""
    spec = (spec or "").strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([wdhms]?)", spec)
    if not m:
        raise argparse.ArgumentTypeError(
            f"invalid duration {spec!r}; use e.g. 30d, 12h, 45m, 2w, 7"
        )
    amount = float(m.group(1))
    unit = m.group(2) or "d"
    factor = {
        "s": timedelta(seconds=1),
        "m": timedelta(minutes=1),
        "h": timedelta(hours=1),
        "d": timedelta(days=1),
        "w": timedelta(weeks=1),
    }[unit]
    return timedelta(seconds=amount * factor.total_seconds())


# --------------------------------------------------------------------------- #
# Embeddings (deterministic hashed bag-of-words; no external deps)
# --------------------------------------------------------------------------- #


def embed(text: str) -> List[float]:
    """Cheap, deterministic 'embedding': hashed unigram+bigram bag of words.

    Good enough for lexical-adjacent similarity without a model dependency.
    Swap this out for a real encoder by overriding KB_EMBED_FN.
    """
    vec = [0.0] * EMBEDDING_DIM
    tokens = tokenize(text)
    grams = list(tokens) + [
        f"{tokens[i]}_{tokens[i + 1]}" for i in range(len(tokens) - 1)
    ]
    for g in grams:
        h = hash(g) & 0xFFFFFFFF
        idx = h % EMBEDDING_DIM
        sign = 1.0 if (h >> 31) & 1 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [v / norm for v in vec]
    return vec


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b:
        return 0.0
    return sum(x * y for x, y in zip(a, b))


# --------------------------------------------------------------------------- #
# Store
# --------------------------------------------------------------------------- #


@dataclass
class Entry:
    id: str
    category: str
    text: str
    confidence: float = 0.5
    hits: int = 0
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)

    @classmethod
    def from_dict(cls, d: Dict) -> "Entry":
        return cls(
            id=str(d.get("id") or uuid.uuid4().hex[:12]),
            category=str(d.get("category") or "uncategorized"),
            text=str(d.get("text") or ""),
            confidence=float(d.get("confidence", 0.5)),
            hits=int(d.get("hits", 0)),
            created_at=str(d.get("created_at") or now_iso()),
            updated_at=str(d.get("updated_at") or now_iso()),
        )

    def to_dict(self) -> Dict:
        return {
            "id": self.id,
            "category": self.category,
            "text": self.text,
            "confidence": round(float(self.confidence), 4),
            "hits": int(self.hits),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class KnowledgeBase:
    """JSONL-backed entry store with a BM25 index."""

    def __init__(self, path: str = ENTRIES_PATH, meta_path: str = META_PATH):
        self.path = path
        self.meta_path = meta_path
        self.entries: List[Entry] = []
        self.meta: Dict = {"queries": 0, "empty_queries": 0, "hits": 0}
        self._index: Dict[str, Counter] = {}
        self._doc_len: Dict[str, int] = {}
        self._avg_len: float = 0.0
        self._df: Counter = Counter()
        self._vectors: Dict[str, List[float]] = {}

    # -- persistence ------------------------------------------------------- #

    def load(self) -> "KnowledgeBase":
        if os.path.exists(self.path):
            with open(self.path, "r", encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        self.entries.append(Entry.from_dict(json.loads(line)))
                    except json.JSONDecodeError as exc:
                        print(
                            f"warning: skipping malformed line {lineno} in {self.path}: {exc}",
                            file=sys.stderr,
                        )
        if os.path.exists(self.meta_path):
            try:
                with open(self.meta_path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    self.meta.update(loaded)
            except (json.JSONDecodeError, OSError):
                pass
        self._rebuild_index()
        return self

    def _rebuild_index(self) -> None:
        self._index = defaultdict(Counter)
        self._doc_len = {}
        self._df = Counter()
        self._vectors = {}
        total = 0
        for e in self.entries:
            toks = tokenize(e.text)
            counts = Counter(toks)
            self._index[e.id] = counts
            self._doc_len[e.id]