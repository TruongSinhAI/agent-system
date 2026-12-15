```python
#!/usr/bin/env python3
"""
kb - Knowledge Base command group.

A small, dependency-free knowledge base for the agent CLI. Entries are
captured as short notes tagged with the task type they were learned during,
retrieved with BM25 (optionally blended with embeddings), and promoted into
reusable playbooks once they prove their worth.

Commands
--------
    kb search "<query>" [--k 5] [--min-score 0.6] [--json] [--no-hybrid]
    kb add --task-type X --note "..." [--tags a,b] [--source Y]
    kb promote <id> --to playbook [--note "..."]
    kb prune [--stale-days 30] [--dry-run] [--min-retrievals 0]
    kb stats [--json] [--zero-only]

The `kb stats` payload is consumed by the dashboard's "Knowledge Coverage"
widget, which highlights task types with zero KB support.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_DB_PATH = os.environ.get(
    "KB_DB",
    os.path.join(os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share")), "agent", "kb.sqlite3"),
)

DEFAULT_K = 5
DEFAULT_MIN_SCORE = 0.6
DEFAULT_STALE_DAYS = 30
HYBRID_WEIGHT = 0.5  # blend: 0.5 * bm25_norm + 0.5 * cosine

# Task types the system is expected to handle. Used to compute coverage.
# Overridable via KB_TASK_TYPES (comma separated) or a tasks registry module.
FALLBACK_TASK_TYPES: Tuple[str, ...] = (
    "code_review",
    "refactor",
    "debugging",
    "testing",
    "documentation",
    "database",
    "api_design",
    "deployment",
    "security",
    "performance",
    "dependency_management",
    "incident_response",
)

STOPWORDS = frozenset(
    """a an the and or but if then else when while for to of in on at by with without
    from into about over under is are was were be been being do does did doing have has
    had having i you he she it we they them us me my your its our their this that these
    those there here what which who whom how why not no nor so than too very can will
    just don should now""".split()
)


def known_task_types() -> Tuple[str, ...]:
    """Resolve the canonical task-type registry (env override > module > fallback)."""
    env = os.environ.get("KB_TASK_TYPES")
    if env:
        return tuple(t.strip() for t in env.split(",") if t.strip())
    try:  # optional integration with the task taxonomy
        from tasks import TASK_TYPES  # type: ignore

        if isinstance(TASK_TYPES, (list, tuple)) and TASK_TYPES:
            return tuple(str(t) for t in TASK_TYPES)
    except Exception:
        pass
    return FALLBACK_TASK_TYPES


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# Tokenisation + BM25
# --------------------------------------------------------------------------- #

_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_+\-.]*")


def tokenize(text: str) -> List[str]:
    return [t for t in _TOKEN_RE.findall((text or "").lower()) if t not in STOPWORDS and len(t) > 1]


@dataclass
class BM25Index:
    """Minimal in-memory BM25 over the loaded entries."""

    k1: float = 1.4
    b: float = 0.75
    docs: List[Tuple[int, List[str]]] = field(default_factory=list)  # (entry_id, tokens)
    df: Counter = field(default_factory=Counter)
    avgdl: float = 0.0
    n_docs: int = 0

    @classmethod
    def build(cls, rows: Sequence[Tuple[int, str]], k1: float = 1.4, b: float = 0.75) -> "BM25Index":
        idx = cls(k1=k1, b=b)
        lengths = []
        for entry_id, text in rows:
            toks = tokenize(text)
            idx.docs.append((entry_id, toks))
            lengths.append(len(toks))
            for term in set(toks):
                idx.df[term] += 1
        idx.n_docs = len(idx.docs)
        idx.avgdl = (sum(lengths) / idx.n_docs) if idx.n_docs else 0.0
        return idx

    def idf(self, term: str) -> float:
        n = self.df.get(term, 0)
        return math.log(1.0 + (self.n_docs - n + 0.5) / (n + 0.5))

    def score(self, query_tokens: Sequence[str], tokens: Sequence[str]) -> float:
        if not tokens or not query_tokens:
            return 0.0
        tf = Counter(tokens)
        dl = len(tokens)
        norm = self.avgdl or 1.0
        total = 0.0
        for term in query_tokens:
            f = tf.get(term, 0)
            if not f:
                continue
            total += self.idf(term) * (f * (self.k1 + 1.0)) / (f + self.k1 * (1.0 - self.b + self.b * dl / norm))
        # Field boost: notes are short, so scale up a little for readability.
        return total


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


# --------------------------------------------------------------------------- #
# Embeddings (optional)
# --------------------------------------------------------------------------- #

class HashingEmbedder:
    """Deterministic, dependency-free bag-of-hashed-features embedder.

    Good enough for lexical-semantic hybridisation without a model download.
    Swap in a real embedder by passing one to `KnowledgeStore(hybrid=True)`.
    """

    def __init__(self, dim: int = 256):
        self.dim = dim

    def embed(self, text: str) -> List[float]:
        vec = [0.0] * self.dim
        toks = tokenize(text)
        for i, tok in enumerate(toks):
            h = hash(tok) & 0xFFFFFFFF
            vec[h % self.dim] += 1.0
            # bigram-ish signal for word order sensitivity
            if i + 1 < len(toks):
                h2 = hash(tok + "|" + toks[i + 1]) & 0xFFFFFFFF
                vec[h2 % self.dim] += 0.5
        norm = math.sqrt(sum(v * v for v in vec))
        if norm:
            vec = [v