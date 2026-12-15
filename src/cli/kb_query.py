"""kb — knowledge-base CLI and planner integration.

Provides:
  * `kb query <task-description>` — semantic lookup against the KB.
  * `kb add` / `kb seed` — populate the KB.
  * `kb stats` — total entries, hit rate, mean latency saved per hit.
  * `Plan` — issues a semantic lookup before dispatching a task and, on a
    hit above the similarity threshold, injects the canonical solution into
    the prompt as a `PRIOR_ART` block and flags the task record with
    `kb_hit: true`.

No third-party dependencies; embeddings are deterministic hashed bag-of-words
vectors so the module is self-contained and reproducible.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import time
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, Iterable, List, Optional, Sequence

KB_PATH_DEFAULT = os.environ.get("KB_PATH", ".kb.json")
SIMILARITY_THRESHOLD = 0.7
EMBED_DIM = 256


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
            latency_saved_s: float = 0.0) -> Entry:
        eid = hashlib.sha1(task_description.encode("utf-8")).hexdigest()[:12]
        entry = Entry(
            id=eid,
            task_description=task_description,
            canonical_solution=canonical_solution,
            embedding=embed(task_description),
            latency_saved_s=latency_saved_s,
        )
        self.entries = [e for e in self.entries if e.id != eid]
        self.entries.append(entry)
        self.save()
        return entry

    # -- lookup ------------------------------------------------------------
    def search(self, task_description: str, threshold: float = SIMILARITY_THRESHOLD
               ) -> Optional[Dict[str, Any]]:
        """Semantic lookup. Returns the best match if similarity >= threshold."""
        qvec = embed(task_description)
        best: Optional[Entry] = None
        best_sim = -1.0
        for entry in self.entries:
            sim = cosine(qvec, entry.embedding)
            if sim > best_sim:
                best_sim, best = sim, entry
        self.queries += 1
        if best is None or best_sim < threshold:
            self.save()
            return None
        best.hits += 1
        self.hits += 1
        self.latency_saved_total += best.latency_saved_s
        self.save()
        return {
            "entry": best,
            "similarity": best_sim,
            "kb_hit": True,
            "threshold": threshold,
        }

    # -- stats -------------------------------------------------------------
    def stats(self) -> Dict[str, Any]:
        total = len(self.entries)
        hit_rate = (self.hits / self.queries) if self.queries else 0.0
        mean_latency_saved = (self.latency_saved_total / self.hits) if self.hits else 0.0
        return {
            "total_entries": total,
            "hit_rate": hit_rate,
            "mean_latency_saved_per_hit": mean_latency_saved,
            "queries": self.queries,
            "hits": self.hits,
            "latency_saved_total_s": self.latency_saved_total,
        }


# --------------------------------------------------------------------------
# Planner
# --------------------------------------------------------------------------

PRIOR_ART_TEMPLATE = (
    "PRIOR_ART\n"
    "{description}\n"
    "Canonical solution:\n"
    "{solution}\n"
    "END PRIOR_ART"
)


class Plan:
    """Builds a dispatch prompt for a task, consulting the KB first."""

    def __init__(self, kb: KB, threshold: float = SIMILARITY_THRESHOLD) -> None:
        self.kb = kb
        self.threshold = threshold

    def prompt_for(self, task_description: str, base_prompt: str = "") -> str:
        hit = self.kb.search(task_description, self.threshold)
        if not hit:
            return base_prompt
        block = PRIOR_ART_TEMPLATE.format(
            description=hit["entry"].task_description,
            solution=hit["entry"].canonical_solution,
        )
        return f"{base_prompt}\n\n{block}".strip() if base