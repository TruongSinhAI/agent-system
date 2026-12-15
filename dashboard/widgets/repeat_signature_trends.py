```python
"""
Dashboard widget: Recurring Task Signatures
===========================================

Clusters today's tasks by semantic similarity of their *normalized*
`task_signature`, renders the top 20 clusters with:

  * cluster size (count)
  * average latency
  * average token cost
  * estimated savings from cache / reuse  (only meaningful once the
    knowledge base at ``knowledge/base/`` is populated)

and exposes a one-click **"Promote to template"** action that writes the
cluster's dominant successful trajectory into ``knowledge/base/`` as a
canonical entry and emits a reusable task template alongside it.

The module is deliberately dependency-light: similarity uses a hashed
character-n-gram embedding with optional pluggable sentence embeddings,
and clustering uses average-link agglomeration over a cosine matrix.

Public entry points
-------------------
    build_widget(task_log, kb)   -> RecurringTaskSignaturesWidget
    widget.render()              -> str (HTML fragment) / dict (JSON mode)
    widget.promote(cluster_id)   -> PromotionResult
"""

from __future__ import annotations

import dataclasses
import hashlib
import html
import json
import math
import re
import statistics
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_TASKS_PER_DAY = 450
DEFAULT_TOP_N = 20
DEFAULT_SIMILARITY_THRESHOLD = 0.62
DEFAULT_MIN_CLUSTER_SIZE = 2
KNOWLEDGE_BASE_DIR = Path("knowledge/base")
TEMPLATE_DIR = Path("knowledge/templates")
NGRAM_SIZE = 3
EMBEDDING_DIM = 512
CACHE_HIT_DISCOUNT = 0.78        # fraction of cost avoided on a cache hit
REUSE_HIT_DISCOUNT = 0.55        # fraction of cost avoided via partial reuse
SCHEMA_VERSION = "1.2"


# --------------------------------------------------------------------------- #
# Task record
# --------------------------------------------------------------------------- #

@dataclass
class TaskRecord:
    """A single executed task as it appears in the daily task log."""

    task_id: str
    task_signature: str
    started_at: float
    latency_ms: float
    token_cost: int
    status: str = "success"          # success | failure | partial | cancelled
    trajectory: Tuple[Dict[str, Any], ...] = ()
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_successful(self) -> bool:
        return self.status == "success"


# --------------------------------------------------------------------------- #
# Signature normalization
# --------------------------------------------------------------------------- #

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = {
    "the", "a", "an", "and", "or", "to", "of", "for", "in", "on", "with",
    "please", "then", "that", "this", "it", "is", "be", "as", "at", "by",
}
_NUM_RE = re.compile(r"\b\d+(\.\d+)?\b")
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I
)
_PATH_RE = re.compile(r"(?:/[\w.\-]+){2,}")
_QUOTED_RE = re.compile(r"([\"'])(.*?)\1", re.S)


def normalize_signature(signature: str) -> str:
    """Reduce a raw task signature to a canonical, comparable form.

    Strips quoted literals, paths, ids, numbers and stopwords, then sorts
    the surviving tokens so that semantically identical requests phrased
    in different orders collapse onto the same key.
    """
    if not signature:
        return ""
    text = signature.strip().lower()
    text = _QUOTED_RE.sub(" <str> ", text)
    text = _UUID_RE.sub(" <id> ", text)
    text = _PATH_RE.sub(" <path> ", text)
    text = _NUM_RE.sub(" <num> ", text)
    tokens = [t for t in _TOKEN_RE.findall(text) if t not in _STOPWORDS and len(t) > 1]
    tokens = [t for t in tokens if not t.startswith("<") or t in ("<str>", "<id>", "<path>", "<num>")]
    # Keep placeholders in place, sort only the lexical content around them.
    lexical = sorted(t for t in tokens if not t.startswith("<"))
    placeholders = [t for t in tokens if t.startswith("<")]
    return " ".join(lexical + placeholders)


def canonical_key(normalized: str) -> str:
    """Stable short hash of a normalized signature (used for cache keys)."""
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------- #
# Embedding + similarity
# --------------------------------------------------------------------------- #

class SignatureEmbedder:
    """Hashed character-n-gram embedder.

    Swap in a real sentence encoder by supplying ``backend`` -- any callable
    ``str -> Sequence[float]``. The default keeps the widget dependency free
    and deterministic across processes.
    """

    def __init__(self, dim: int = EMBEDDING_DIM, ngram: int = NGRAM_SIZE,
                 backend: Optional[Callable[[str], Sequence[float]]] = None) -> None:
        self.dim = dim
        self.ngram = ngram
        self.backend = backend

    def embed(self, text: str) -> List[float]:
        if self.backend is not None:
            vec = [float(x) for x in self.backend(text)]
            return _l2_normalize(vec)

        vec = [0.0] * self.dim
        padded = f" {text} "
        for i in range(max(0, len(padded) - self.ngram + 1)):
            gram = padded[i:i + self.ngram]
            h = int.from_bytes(hashlib.blake2b(gram.encode(), digest_size=4).digest(), "big")
            bucket = h % self.dim
            sign = 1.0 if (h >> 32) & 1 else -1.0
            # Down-weight very long grams (usually formatting noise).
            weight = 1.0 / (1.0 + 0.15 * max(0, len(gram) - self.ngram))
            vec[bucket] += sign * weight
        return _l2_normalize(vec)


def _l2_normalize(vec: Sequence[float]) -> List[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm <= 1e-12:
        return [0.0] * len(vec)
    return [x / norm for x in vec]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


# --------------------------------------------------------------------------- #
# Clustering
# --------------------------------------------------------------------------- #

@dataclass
class Cluster:
    cluster_id: str
    centroid_signature: str
    tasks: List[TaskRecord]
    members: List[str]
    avg_latency_ms: float
    avg_token_cost: float
    total_token_cost: float
    total_latency_ms: float
    dominant_trajectory: Tuple[Dict[str, Any], ...]
    success_rate: float
    estimated_savings: SavingsEstimate
    cohesion: float

    @property
    def count(self) -> int:
        return len(self.members)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "representative_signature": self.centroid_signature,
            "count": self.count,
            "avg_latency_ms": round(self.avg_latency_ms, 2),
            "avg_token_cost": round(self.avg_token_cost, 2),
           