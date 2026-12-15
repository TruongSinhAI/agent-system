```python
"""Knowledge-base wiring for the live execution path.

Every task is preceded by a retrieval step:

    1. embed the prompt
    2. query entries.jsonl, restricted to status == "promoted"
    3. return the top-3 entries with cosine similarity >= 0.82
    4. inject them into the system prompt under "## Prior Institutional Knowledge"
       together with an explicit precedence instruction
    5. increment hit_count for each returned entry and record the retrieved ids
       in the run record so retrieval accuracy can be measured afterwards
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

ENTRIES_PATH = os.environ.get("KB_ENTRIES_PATH", "entries.jsonl")
RUNS_PATH = os.environ.get("KB_RUNS_PATH", "runs.jsonl")

KB_STATUS_REQUIRED = "promoted"
KB_TOP_K = 3
KB_THRESHOLD = 0.82

EMBED_DIM = int(os.environ.get("KB_EMBED_DIM", "512"))

KNOWLEDGE_HEADER = "## Prior Institutional Knowledge"
KNOWLEDGE_INSTRUCTION = (
    "If a prior entry applies, follow it and cite its id; if it conflicts with "
    "the current request, prefer the current request and flag the conflict."
)

# Optional pluggable embedder; falls back to a deterministic hashed embedding.
EmbedFn = Callable[[str], Sequence[float]]
_embed_fn: Optional[EmbedFn] = None


def set_embedder(fn: EmbedFn) -> None:
    """Register the production embedding function (e.g. a hosted model)."""
    global _embed_fn
    _embed_fn = fn


def embed(text: str) -> List[float]:
    """Embed `text`, preferring the registered embedder over the fallback."""
    text = (text or "").strip()
    if not text:
        return [0.0] * EMBED_DIM
    if _embed_fn is not None:
        return [float(x) for x in _embed_fn(text)]
    return _hash_embed(text)


def _hash_embed(text: str) -> List[float]:
    """Deterministic bag-of-trigrams hashing embedding (offline fallback)."""
    vec = [0.0] * EMBED_DIM
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    grams = list(tokens) + [
        " ".join(tokens[i : i + 2]) for i in range(len(tokens) - 1)
    ] + [
        " ".join(tokens[i : i + 3]) for i in range(len(tokens) - 2)
    ]
    for gram in grams:
        digest = hashlib.sha256(gram.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:4], "big") % EMBED_DIM
        sign = 1.0 if digest[4] & 1 else -1.0
        vec[idx] += sign
    norm = sum(v * v for v in vec) ** 0.5
    if norm > 0:
        vec = [v / norm for v in vec]
    return vec


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


# --------------------------------------------------------------------------- #
# Retrieval result
# --------------------------------------------------------------------------- #


@dataclass
class KnowledgeHit:
    id: str
    text: str
    similarity: float
    title: Optional[str] = None
    tags: List[str] = field(default_factory=list)

    def render(self) -> str:
        head = f"- [{self.id}]"
        if self.title:
            head += f" {self.title}"
        tags = f" (tags: {', '.join(self.tags)})" if self.tags else ""
        return f"{head}{tags}\n  {self.text}"


@dataclass
class KnowledgeRetrieval:
    prompt: str
    hits: List[KnowledgeHit]
    query_vector: List[float]
    scanned: int
    latency_ms: float
    threshold: float = KB_THRESHOLD
    top_k: int = KB_TOP_K

    @property
    def entry_ids(self) -> List[str]:
        return [h.id for h in self.hits]

    @property
    def injected(self) -> bool:
        return bool(self.hits)

    def as_record(self) -> Dict[str, Any]:
        """Shape persisted onto the run record for accuracy measurement."""
        return {
            "enabled": True,
            "retrieved_ids": self.entry_ids,
            "similarities": {h.id: round(h.similarity, 4) for h in self.hits},
            "count": len(self.hits),
            "injected": self.injected,
            "threshold": self.threshold,
            "top_k": self.top_k,
            "scanned": self.scanned,
            "latency_ms": round(self.latency_ms, 2),
        }


# --------------------------------------------------------------------------- #
# Entry store
# --------------------------------------------------------------------------- #


def _now() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def _read_jsonl(path: str) -> List[Dict[str, Any]]:
    if not os.path.exists(path):
        return []
    rows: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
