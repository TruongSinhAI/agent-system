"""kb — knowledge-base CLI and planner integration.

Provides:
  * `kb query <task-description> --task-type X [--limit N]` — semantic lookup
    against the KB, optionally filtered by task type / tag, printing a compact
    preflight brief: median duration, median tool calls, median tokens, retry
    rate, and the 3 most common failure tags.
  * `kb add` / `kb seed` — populate the KB.
  * `kb stats` — total entries, hit rate, mean latency saved per hit.
  * `Plan` — issues a semantic lookup before dispatching a task and, on a
    hit above the similarity threshold, injects the canonical solution into
    the prompt as a `PRIOR_ART` block and flags the task record with
    `kb_hit: true`. Every dispatched task also receives a `PREFLIGHT` context
    block built from the top-N prior records of the same task type.

No third-party dependencies; embeddings are deterministic hashed bag-of-words
vectors so the module is self-contained and reproducible.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import statistics
import time
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, Iterable, List, Optional, Sequence

KB_PATH_DEFAULT = os.environ.get("KB_PATH", ".kb.json")
SIMILARITY_THRESHOLD = 0.7
EMBED_DIM = 256
DEFAULT_QUERY_LIMIT = 5
TOP_FAILURE_TAGS = 3


# --------------------------------------------------------------------------
# Embeddings
# --------------------------------------------------------------------------

def _tokens(text: str) -> List[str]:
    return [t for t in "".join(c.lower() if c.isalnum() else " " for c in text).split() if t]


def embed(text: str, dim: int = EMBED_DIM) -> List[float]:
    """Deterministic hashed bag-of-words embedding, L2-normalised."""
    vec = [0.0] * dim
    for tok in _tokens(text):
        h = int(hashlib.sha256(tok.encode("utf-8")).hexdigest(), 16)
        vec[h % dim] += 1.0
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [v / norm for v in vec]
    return vec


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b:
        return 0.0
    return sum(x * y for x, y in zip(a, b))


def _median(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    return float(statistics.median(values))


# --------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------

@dataclass
class Entry:
    id: str
    task_description: str
    canonical_solution: str
    embedding: List[float] = field(default_factory=list)
    latency_saved_s: float = 0.0
    hits: int = 0
    created_at: float = field(default_factory=time.time)
    task_type: str = ""
    tags: List[str] = field(default_factory=list)
    duration_s: float = 0.0
    tool_calls: int = 0
    tokens: int = 0
    retries: int = 0
    failures: int = 0
    failure_tags: List[str] = field(default_factory=list)

    def to_json(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, d: Dict[str, Any]) -> "Entry":
        return cls(
            id=d["id"],
            task_description=d["task_description"],
            canonical_solution=d["canonical_solution"],
            embedding=d.get("embedding") or embed(d["task_description"]),
            latency_saved_s=float(d.get("latency_saved_s", 0.0)),
            hits=int(d.get("hits", 0)),
            created_at=float(d.get("created_at", time.time())),
            task_type=d.get("task_type", ""),
            tags=list(d.get("tags") or []),
            duration_s=float(d.get("duration_s", 0.0)),
            tool_calls=int(d.get("tool_calls", 0)),
            tokens=int(d.get("tokens", 0)),
            retries=int(d.get("retries", 0)),
            failures=int(d.get("failures", 0)),
            failure_tags=list(d.get("failure_tags") or []),
        )


class KB:
    def __init__(self, path: str = KB_PATH_DEFAULT) -> None:
        self.path = path
        self.entries: List[Entry] = []
        self.queries: int = 0
        self.hits: int = 0
        self.latency_saved_total: float = 0.0
        self._load()

    # -- persistence -------------------------------------------------------
    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        with open(self.path, "r", encoding="utf-8") as fh:
            blob = json.load(fh)
        self.entries = [Entry.from_json(e) for e in blob.get("entries", [])]
        self.queries = int(blob.get("queries", 0))
        self.hits = int(blob.get("hits", 0))
        self.latency_saved_total = float(blob.get("latency_saved_total", 0.0))

    def save(self) -> None:
        blob = {
            "entries": [e.to_json() for e in self.entries],
            "queries": self.queries,
            "hits": self.hits,
            "latency_saved_total": self.latency_saved_total,
        }
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(blob, fh, indent=2, sort_keys=True)

    # -- mutations ---------------------------------------------------------
    def add(self, task_description: str, canonical_solution: str,
            latency_saved_s: float = 0.0, task_type: str = "",
            tags: Optional[Iterable[str]] = None,
            duration_s: float = 0.0, tool_calls: int = 0,
            tokens: int = 0, retries: int = 0, failures: int = 0,
            failure_tags: Optional[Iterable[str]] = None) -> Entry:
        eid = hashlib.sha1(task_description.encode("utf-8")).hexdigest()[:12]
        entry = Entry(
            id=eid,
            task_description=task_description,
            canonical_solution=canonical_solution,
            embedding=embed(task_description),
            latency_saved_s=latency_saved_s,
            task_type=task_type,
            tags=list(tags or []),
            duration_s=duration_s,
            tool_calls=tool_calls,
            tokens=tokens,
            retries=retries,
            failures=failures,
            failure_tags=list(failure_tags or []),
        )
        self.entries = [e for e in self.entries if e.id != eid]
        self.entries.append(entry)
        self.save()
        return entry

    # -- lookup ------------------------------------------------------------
    def _matches(self, entry: Entry, task_type: Optional[str],
                 tag: Optional[str]) -> bool:
        if task_type and entry.task