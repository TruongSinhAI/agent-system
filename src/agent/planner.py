```python
"""Planner with pre-plan knowledge-base retrieval.

Before a plan is generated, the task's intent is used to retrieve up to k
prior task records from the KnowledgeBase using hybrid retrieval (BM25 over
`intent_summary` fused with embedding cosine similarity).  The resulting hits
are injected into the planner system prompt inside a `<prior_precedents>`
block, and provenance (`kb_hit`, `kb_entry_ids`) is written back onto the
task record so retrieval quality is measurable and attributable.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Iterable, Protocol, Sequence

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# Confidence vocabulary
# --------------------------------------------------------------------------

_CONFIDENCE_ORDER: dict[str, int] = {
    "low": 0,
    "medium": 1,
    "high": 2,
}


def _meets_min_confidence(entry_confidence: str, minimum: str) -> bool:
    """Return True when `entry_confidence` is at least as strong as `minimum`."""
    return _CONFIDENCE_ORDER.get(entry_confidence, -1) >= _CONFIDENCE_ORDER.get(
        minimum, 0
    )


# --------------------------------------------------------------------------
# Retrieval interface
# --------------------------------------------------------------------------


class KnowledgeBase(Protocol):
    """Hybrid retriever contract.

    Implementations must fuse lexical (BM25 over `intent_summary`) and
    semantic (cosine similarity over the entry embedding) scores and return
    results ordered by descending fused score.
    """

    def search(
        self,
        query: str,
        k: int = 5,
        min_confidence: str = "medium",
    ) -> list["KBHit"]:  # pragma: no cover - protocol
        ...


@dataclass(slots=True)
class KBHit:
    """A single retrieved precedent."""

    entry_id: str
    score: float
    confidence: str
    task_type: str
    steps_taken: Sequence[str]
    tools_used: Sequence[str]
    reuse_count: int
    intent_summary: str = ""
    bm25_score: float = 0.0
    cosine_score: float = 0.0


# --------------------------------------------------------------------------
# Task record
# --------------------------------------------------------------------------


@dataclass
class TaskRecord:
    """The unit of work handed to the planner.

    `kb_hit` / `kb_entry_ids` are populated by the pre-plan retrieval step and
    are the fields of record for retrieval attribution and offline evaluation.
    """

    task_id: str
    intent: str
    constraints: dict[str, Any] = field(default_factory=dict)

    # ---- retrieval provenance (set by retrieve_precedents) ----
    kb_hit: bool = False
    kb_entry_ids: list[str] = field(default_factory=list)
    kb_scores: dict[str, float] = field(default_factory=dict)

    # ---- planner output ----
    plan: str | None = None

    def retrieval_metrics(self) -> dict[str, Any]:
        """Shape used by the eval harness / metrics sink."""
        return {
            "task_id": self.task_id,
            "kb_hit": self.kb_hit,
            "kb_entry_ids": list(self.kb_entry_ids),
            "kb_n_hits": len(self.kb_entry_ids),
            "kb_top_score": max(self.kb_scores.values(), default=0.0),
        }


# --------------------------------------------------------------------------
# Pre-plan retrieval
# --------------------------------------------------------------------------

DEFAULT_K = 5
DEFAULT_MIN_CONFIDENCE = "medium"


def retrieve_precedents(
    kb: KnowledgeBase,
    task: TaskRecord,
    *,
    k: int = DEFAULT_K,
    min_confidence: str = DEFAULT_MIN_CONFIDENCE,
) -> list[KBHit]:
    """Run the pre-plan retrieval step and stamp provenance onto `task`.

    Calls `KnowledgeBase.search(query=task.intent, k=5, min_confidence='medium')`
    which performs hybrid retrieval: BM25 over `intent_summary` fused with
    embedding cosine similarity.  Always mutates `task.kb_hit` and
    `task.kb_entry_ids`, even on an empty result set, so that misses are
    attributable rather than silently absent.
    """
    query = (task.intent or "").strip()

    # Clear any stale provenance from a previous attempt at this task.
    task.kb_hit = False
    task.kb_entry_ids = []
    task.kb_scores = {}

    if not query:
        logger.warning("task %s has empty intent; skipping KB retrieval", task.task_id)
        return []

    hits: list[KBHit] = kb.search(
        query=task.intent,
        k=k,
        min_confidence=min_confidence,
    )

    # Defensive re-filter: never let a below-threshold entry through, even if
    # the retriever over-returned.
    hits = [h for h in hits if _meets_min_confidence(h.confidence, min_confidence)]

    # De-duplicate by entry id, keeping the strongest occurrence.
    deduped: dict[str, KBHit] = {}
    for hit in hits:
        existing = deduped.get(hit.entry_id)
        if existing is None or hit.score > existing.score:
            deduped[hit.entry_id] = hit
    hits = list(deduped.values())[:k]

    task.kb_entry_ids = [h.entry_id for h in hits]
    task.kb_scores = {h.entry_id: h.score for h in hits}
    task.kb_hit = bool(hits)

    logger.info(
        "pre-plan retrieval task=%s kb_hit=%s hits=%d ids=%s",
        task.task_id,
        task.kb_hit,
        len(hits),
        task.kb_entry_ids,
    )
    return hits


# --------------------------------------------------------------------------
# Prompt construction
# --------------------------------------------------------------------------


def _dedent_steps(steps: Iterable[str]) -> str:
    """Flatten a step list into a single ' -> '-joined line."""
    cleaned = [str(s).strip() for s in steps if str(s).strip()]
    return " -> ".join(cleaned) if cleaned else "(no steps recorded)"


def format_prior_precedents(hits: Sequence[KBHit]) -> str:
    """Render hits as the `<prior_precedents>` prompt block.

    One line per hit, pipe-delimited:

        Task type: X | Approach that worked: <steps_taken> | Tools: <tools_used> | Reused N times
    """
    if not hits:
        return "<prior_precedents>\n(none)\n</prior_precedents>"

    lines: list[str] = []
    for hit in hits:
        lines.append(
            "Task type: {task_type} | "
            "Approach that worked: {approach} | "
            "Tools: {tools