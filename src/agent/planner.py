```python
"""Planner with pre-plan knowledge-base retrieval.

Before a plan is generated, the task's intent is used to retrieve up to k
prior task records from the KnowledgeBase using hybrid retrieval (BM25 over
`intent_summary` fused with embedding cosine similarity).  The resulting hits
are injected into the planner system prompt inside a `<prior_precedents>`
block, and provenance (`kb_hit`, `kb_entry_ids`) is written back onto the
task record so retrieval quality is measurable and attributable.

On top of that, every planning phase begins with a mandatory
`retrieve_playbooks(intent)` step.  It asks the knowledge base for the top-3
highest-`hit_count` entries whose similarity to the intent exceeds 0.85.  When
such entries exist they are injected into the system prompt as a
`PROVEN PLAN (used N times successfully)` block and the task is planned with
`plan_mode='adapt'`; otherwise it falls back to `plan_mode='from_scratch'`.
`kb_hit=true|false` is logged on every task so retrieval coverage is
measurable regardless of outcome.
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

# --------------------------------------------------------------------------
# Proven-plan retrieval thresholds
# --------------------------------------------------------------------------

#: How many proven playbooks are injected into the system prompt.
PROVEN_PLAN_TOP_N = 3
#: Similarity floor a playbook must clear to be considered "proven".
PROVEN_PLAN_MIN_SIMILARITY = 0.85

#: Planning modes.
PLAN_MODE_ADAPT = "adapt"
PLAN_MODE_FROM_SCRATCH = "from_scratch"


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

    def search_playbooks(
        self,
        query: str,
        *,
        top_n: int = PROVEN_PLAN_TOP_N,
        min_similarity: float = PROVEN_PLAN_MIN_SIMILARITY,
    ) -> list["KBHit"]:  # pragma: no cover - protocol
        """Return the `top_n` highest-`hit_count` entries with similarity >
        `min_similarity`, ordered by descending `hit_count`."""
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
    hit_count: int = 0


# --------------------------------------------------------------------------
# Task record
# --------------------------------------------------------------------------


@dataclass
class TaskRecord:
    """The unit of work handed to the planner.

    `kb_hit` / `kb_entry_ids` are populated by the pre-plan retrieval step and
    are the fields of record for retrieval attribution and offline evaluation.
    `plan_mode` is set by the mandatory `retrieve_playbooks` step and decides
    whether the planner adapts a proven plan or drafts one from scratch.
    """

    task_id: str
    intent: str
    constraints: dict[str, Any] = field(default_factory=dict)

    # ---- retrieval provenance (set by retrieve_precedents) ----
    kb_hit: bool = False
    kb_entry_ids: list[str] = field(default_factory=list)
    kb_scores: dict[str, float] = field(default_factory=dict)

    # ---- proven-plan provenance (set by retrieve_playbooks) ----
    plan_mode: str = PLAN_MODE_FROM_SCRATCH
    playbook_ids: list[str] = field(default_factory=list)
    playbook_hit_count: int = 0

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
            "plan_mode": self.plan_mode,
            "playbook_ids": list(self.playbook_ids),
            "playbook_hit_count": self.playbook_hit_count,
        }


# --------------------------------------------------------------------------
# Mandatory proven-plan retrieval (top of the planning phase)
# --------------------------------------------------------------------------


def retrieve_playbooks(
    intent: str,
    kb: KnowledgeBase,
    *,
    top_n: int = PROVEN_PLAN_TOP_N,
    min_similarity: float = PROVEN_PLAN_MIN_SIMILARITY,
    task: TaskRecord | None = None,
) -> list[KBHit]:
    """Mandatory first step of the planning phase.

    Queries the knowledge base for the top-`top_n` highest-`hit_count` entries
    whose similarity to `intent` is strictly greater than `min_similarity`.
    When at least one such entry is found the caller must plan with
    `plan_mode='adapt'` (see `format_proven_plans`); otherwise the planner
    falls back to `plan_mode='from_scratch'`.

    `kb_hit=true|false` is always logged so retrieval coverage is measurable
    on every task, hit or miss