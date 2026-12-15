```python
"""
task_reflection.py
==================

Post-task reflection hook for the agent runtime.

Every task that the executor runs -- including all 504 daily tasks -- is
automatically distilled into a structured knowledge entry once it finishes.
No manual curation is required: the hook is registered in the task executor's
``finally`` block so it fires for every terminal outcome, and only *successful*
traces are distilled into the knowledge base (KB).

Each knowledge entry has the shape::

    {
        "task_signature":     "<normalized_intent>::<tool_sequence>",
        "inputs_hash":        "<sha256 of canonicalized inputs>",
        "winning_strategy":   "<strategy label that produced the result>",
        "tokens_used":        int,
        "latency_ms":         int,
        "reusable_snippet":   "<copy-pasteable code / prompt fragment>",
        "use_count":          int,
        "embedding":          [<float>, ...],
    }

A ``similarity_gate`` guards insertion: when the incoming entry's embedding is
cosine-similar (>= ``0.92``) to an existing entry, the near-duplicate is
*merged* -- ``use_count`` is incremented and the cheaper/faster statistics are
kept -- instead of writing a new row.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
from dataclasses import dataclass, field, asdict
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

__all__ = [
    "KnowledgeEntry",
    "KnowledgeBase",
    "similarity_gate",
    "on_task_complete",
    "register_reflection_hook",
    "normalize_intent",
    "tool_sequence_signature",
    "inputs_hash",
    "DEFAULT_SIMILARITY_THRESHOLD",
]

DEFAULT_SIMILARITY_THRESHOLD = 0.92


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------

_STOPWORDS = {
    "a", "an", "the", "please", "for", "to", "of", "and", "or", "then",
    "me", "my", "this", "that", "it", "with", "using", "use",
}

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def normalize_intent(intent: str) -> str:
    """Reduce a free-form task intent to a stable canonical string.

    Lower-cases, strips punctuation, removes stopwords and collapses
    whitespace so that "Please summarize the report" and
    "summarize report!" collapse onto the same signature.
    """
    if not intent:
        return ""
    text = intent.lower().replace("\n", " ").strip()
    tokens = [t for t in _TOKEN_RE.findall(text) if t not in _STOPWORDS]
    return " ".join(tokens)


def tool_sequence_signature(tools: Sequence[Any]) -> str:
    """Canonical representation of the tool call sequence.

    Consecutive repeated calls are collapsed with a repeat marker so that a
    20-iteration retry loop does not produce an unrelated signature.
    """
    names: List[str] = []
    for call in tools or ():
        name = call.get("tool") if isinstance(call, dict) else getattr(call, "tool", None)
        names.append(str(name or call))

    collapsed: List[str] = []
    for name in names:
        if collapsed and collapsed[-1].split("x")[0] == name:
            base, _, count = collapsed[-1].partition("x")
            collapsed[-1] = f"{base}x{int(count or 1) + 1}"
        else:
            collapsed.append(name)
    return "->".join(collapsed)


def inputs_hash(inputs: Any) -> str:
    """Deterministic sha256 over the canonical JSON form of the inputs."""
    try:
        blob = json.dumps(inputs, sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        blob = repr(inputs)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _default_embedder(entry: Dict[str, Any]) -> List[float]:
    """Cheap deterministic bag-of-words embedding used when no model is wired.

    Swap in a real encoder via ``KnowledgeBase(embedder=...)``; the gate only
    requires *some* consistent vector space.
    """
    text = f"{entry['task_signature']} {entry['winning_strategy']}"
    vocab = sorted(set(_TOKEN_RE.findall(text.lower())))
    vec = [0.0] * len(vocab)
    for token in _TOKEN_RE.findall(text.lower()):
        if token in vocab:
            vec[vocab.index(token)] += 1.0
    return vec


# ---------------------------------------------------------------------------
# Knowledge entry
# ---------------------------------------------------------------------------

@dataclass
class KnowledgeEntry:
    task_signature: str
    inputs_hash: str
    winning_strategy: str
    tokens_used: int
    latency_ms: int
    reusable_snippet: str
    use_count: int = 1
    embedding: List[float] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    last_used_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def merge(self, other: "KnowledgeEntry") -> "KnowledgeEntry":
        """Fold a near-duplicate ``other`` into this entry."""
        self.use_count += other.use_count
        self.last_used_at = max(self.last_used_at, other.last_used_at)
        # keep the cheapest strategy observed
        if other.tokens_used and (
            not self.tokens_used or other.tokens_used < self.tokens_used
        ):
            self.tokens_used = other.tokens_used
            self.latency_ms = other.latency_ms
            self.reusable_snippet = other.reusable_snippet or self.reusable_snippet
        return self


# ---------------------------------------------------------------------------
# Similarity gate
# ---------------------------------------------------------------------------

def similarity_gate(
    candidate: KnowledgeEntry,
    existing: Iterable[KnowledgeEntry],
    threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
) -> Optional[KnowledgeEntry]:
    """Return the best existing entry whose cosine similarity >= ``threshold``.

    ``None`` means the candidate is novel and should be inserted as a new row.
    """
    best: Optional[KnowledgeEntry] = None
    best_score = 0.0
    for entry in existing:
        score = _cosine(candidate.embedding, entry.embedding)
        if score >= threshold and score > best_score:
            best, best_score = entry, score
    return best


# ---------------------------------------------------------------------------
# Knowledge base
# ---------------------------------------------------------------------------

class KnowledgeBase:
    """In-process KB with an optional pluggable persistence callback."""

    def __init__(
        self,
        embedder: Optional[Callable[[Dict[str, Any]], List[float]]] = None,
        threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
        persist: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self._entries: List[KnowledgeEntry] = []
        self._lock = threading.Lock()
        self._embedder = embedder or _default_embedder
        self.threshold = threshold