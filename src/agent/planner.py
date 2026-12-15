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

Finally, before planning, the planner queries the knowledge base for a
matching *signature*.  When a recipe exists with `sample_count >= 3` and
`confidence >= 0.8` it is injected into the system prompt as
`Proven approach for similar tasks: <recipe>` and the planner flag
`reuse_recipe=true` is set.  When no recipe matches, `explore=true` is set and
the run is marked as a knowledge-base candidate.  The branch taken is logged
so the miner can score recipe effectiveness.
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

# --------------------------------------------------------------------------
# Recipe reuse thresholds
# --------------------------------------------------------------------------

#: Minimum number of observed samples a recipe must have to be reused.
RECIPE_MIN_SAMPLES = 3
#: Minimum recipe confidence required before it may be injected.
RECIPE_MIN_CONFIDENCE = 0.8

#: Branch labels used in the reuse/explore log line.
BRANCH_REUSE = "reuse_recipe"
BRANCH_EXPLORE = "explore"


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

    def lookup_recipe(
        self,
        signature: str,
    ) -> "Recipe | None":  # pragma: no cover - protocol
        """Return the recipe registered for `signature`, or None."""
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


@dataclass(slots=True)
class Recipe:
    """A mined, reusable approach keyed by task signature."""

    signature: str
    recipe: str
    sample_count: int
    confidence: float

    def is_reusable(
        self,
        *,
        min_samples: int = RECIPE_MIN_SAMPLES,
        min_confidence: float = RECIPE_MIN_CONFIDENCE,
    ) -> bool:
        """True when the recipe has enough evidence to be injected."""
        return self.sample_count >= min_samples and self.confidence >= min_confidence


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
    `reuse_recipe` / `explore` / `kb_candidate` are set by `resolve_recipe`
    and record which pre-planning branch was taken.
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

    # ---- recipe reuse provenance (set by resolve_recipe) ----
    reuse_recipe: bool = False
    explore: bool = False
    kb_candidate: bool = False
    recipe_signature: str = ""
    recipe_text: str = ""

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
            "reuse_recipe": self.reuse_recipe,
            "explore": self.explore,
            "kb_candidate": self.kb_candidate,
            "recipe_signature": self.recipe_signature,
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
) -> list[