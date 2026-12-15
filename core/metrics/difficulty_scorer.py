```python
"""task_difficulty.py

Difficulty & risk scoring for agent tasks, plus dashboard reporting.

The scorer assigns every task a 0-100 difficulty/risk score built from four
signals:

  (a) unseen tool combinations   - the tool set requested by the task has never
                                   been observed together in the corpus
  (b) novel parameter ranges     - one or more parameters fall outside the
                                   historically observed min/max envelope
  (c) historical similarity      - nearest-neighbour search over task
                                   embeddings, weighted toward *failed* tasks
  (d) blast radius               - cost of side effects: write / delete /
                                   external call

The resulting score (and its full breakdown) is persisted on the task record so
that later analysis can stratify outcomes by difficulty bucket.  A weekly job
emits a `difficulty_index` histogram, and the dashboard widget now reports a
dual metric: overall success rate plus success rate stratified by difficulty
bucket (low / med / high).
"""

from __future__ import annotations

import hashlib
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

WEIGHTS: Mapping[str, float] = {
    "unseen_tool_combo": 0.25,
    "novel_param_range": 0.20,
    "historical_similarity": 0.30,
    "blast_radius": 0.25,
}

# A task is "high" risk when more than this fraction of actions are destructive.
BLAST_RADIUS_WRITE = 1.0
BLAST_RADIUS_DELETE = 3.0
BLAST_RADIUS_EXTERNAL = 2.0
BLAST_RADIUS_READ = 0.1

BUCKET_BOUNDS = {"low": 34.0, "med": 67.0}  # [0,34) low, [34,67) med, [67,100] high

HISTOGRAM_BINS = 10  # width of each difficulty_index histogram bucket


class ActionKind(str, Enum):
    READ = "read"
    WRITE = "write"
    DELETE = "delete"
    EXTERNAL_CALL = "external_call"


BLAST_COST: Mapping[ActionKind, float] = {
    ActionKind.READ: BLAST_RADIUS_READ,
    ActionKind.WRITE: BLAST_RADIUS_WRITE,
    ActionKind.DELETE: BLAST_RADIUS_DELETE,
    ActionKind.EXTERNAL_CALL: BLAST_RADIUS_EXTERNAL,
}


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #


@dataclass
class Parameter:
    name: str
    value: float
    unit: str = ""


@dataclass
class DifficultyBreakdown:
    unseen_tool_combo: float = 0.0
    novel_param_range: float = 0.0
    historical_similarity: float = 0.0
    blast_radius: float = 0.0
    matched_failed_neighbours: int = 0

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DifficultyScore:
    """Persisted difficulty/risk score for a single task."""

    difficulty_index: float
    bucket: str
    breakdown: DifficultyBreakdown
    scored_at: str
    scorer_version: str = "1.0.0"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "difficulty_index": round(self.difficulty_index, 2),
            "bucket": self.bucket,
            "breakdown": self.breakdown.as_dict(),
            "scored_at": self.scored_at,
            "scorer_version": self.scorer_version,
        }


@dataclass
class Task:
    task_id: str
    tools: Sequence[str]
    parameters: Sequence[Parameter] = field(default_factory=list)
    actions: Sequence[ActionKind] = field(default_factory=list)
    embedding: Sequence[float] = field(default_factory=list)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    # ---- populated by the scorer / executor -------------------------------
    difficulty: Optional[DifficultyScore] = None
    outcome: Optional[str] = None  # "success" | "failure" | None (in-flight)

    @property
    def succeeded(self) -> Optional[bool]:
        if self.outcome is None:
            return None
        return self.outcome == "success"

    def difficulty_bucket(self) -> Optional[str]:
        return self.difficulty.bucket if self.difficulty else None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "tools": list(self.tools),
            "parameters": [asdict(p) for p in self.parameters],
            "actions": [a.value for a in self.actions],
            "created_at": self.created_at.isoformat(),
            "outcome": self.outcome,
            "difficulty": self.difficulty.as_dict() if self.difficulty else None,
        }


# --------------------------------------------------------------------------- #
# Scorer
# --------------------------------------------------------------------------- #


class DifficultyScorer:
    """Scores tasks on the four signals described in the module docstring.

    The scorer keeps rolling baselines (observed tool combinations, parameter
    envelopes, and a corpus of completed tasks) that are updated as tasks are
    scored, so "unseen" and "novel" are always relative to history.
    """

    def __init__(
        self,
        weights: Optional[Mapping[str, float]] = None,
        neighbours: int = 25,
        failure_weight: float = 3.0,
    ) -> None:
        self.weights = dict(weights or WEIGHTS)
        self.neighbours = neighbours
        self.failure_weight = failure_weight

        self._tool_combos: Counter[frozenset] = Counter()
        self._param_envelopes: Dict[str, tuple[float, float]] = {}
        self._corpus: List[tuple[List[float], bool]] = []  # (embedding, failed?)

    # ------------------------------------------------------------------ #
    # (a) unseen tool combinations
    # ------------------------------------------------------------------ #
    def _score_unseen_tools(self, tools: Sequence[str]) -> tuple[float, str]:
        combo = frozenset(tools)
        if not combo:
            return 0.0, "no tools requested"
        seen = self._tool_combos[combo]
        if seen == 0:
            return 1.0, f"unseen combination of {len(combo)} tools"
        # Decay: heavily-seen combos approach 0.
        return 1.0 / (1.0 + seen), f"seen {seen}x"

    # ------------------------------------------------------------------ #
    # (b) novel parameter ranges
    # ------------------------------------------------------------------ #
    def _score_novel_params(
        self, parameters: Sequence[Parameter]
    ) -> tuple[float, List[str]]:
        if not parameters:
            return 0.0, []
        novel: List[str] = []
        for p in parameters:
            envelope = self._param_envelopes.get(p.name)
            if envelope is None:
                novel.append(f"{p.name}:first_observation")
                continue
            lo, hi = envelope
            if p.value < lo or p.value > hi:
                novel.append(f"{p.name}:{p.value} not in [{lo}, {hi}]")
        # Partial novelty is rewarded proportionally.
        return len(novel) / len(parameters), novel

    # ------------------------------------------------------------------ #
    # (c) historical similarity to failed tasks
    # ------------------------------------------------------------------ #
    def _score_similarity(self, embedding: Sequence[float]) -> tuple[float, int]:
        if not embedding or not self._corpus:
            return 0.0, 0
        scored: List[tuple[float, bool]] = []
        for emb, failed in self._corpus:
            scored.append((self._cosine