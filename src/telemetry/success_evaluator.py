```python
"""Task outcome classification, quality scoring, and ledger persistence.

Replaces the previous binary pass/fail signal. The old detector reported a
100.0% success rate with 0 failures over 7 days, which is a degenerate
signal: it only catches hard exceptions and misses semantic failures.

This module classifies every task into one of three tiers:

    success   - explicit acceptance criteria met
    degraded  - task completed but with retries, fallbacks, empty results,
                or partial output
    failure   - task did not complete, or acceptance criteria not met

All three tiers are persisted to the task ledger together with a
``quality_score`` in [0, 1] derived from retry count, output length sanity
checks, and self-verification assertions.

``degraded`` and ``low_quality_score`` events are emitted to the same stream
currently used for failures.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence


# ---------------------------------------------------------------------------
# Outcome tiers
# ---------------------------------------------------------------------------

class Outcome(str, Enum):
    SUCCESS = "success"
    DEGRADED = "degraded"
    FAILURE = "failure"


SUCCESS = Outcome.SUCCESS
DEGRADED = Outcome.DEGRADED
FAILURE = Outcome.FAILURE


# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class QualityThresholds:
    """Tunable knobs for the quality score and degraded classification."""

    # Retry penalty: each retry beyond the first costs this much quality.
    retry_penalty: float = 0.15
    # Quality floor below which a low_quality_score event is emitted.
    low_quality_floor: float = 0.60
    # Output length sanity: expected minimum, in characters, for non-empty
    # textual output. Below this the output is treated as suspect.
    min_output_chars: int = 24
    # Output length sanity: ratio of actual to expected length below which
    # output is considered truncated / partial.
    min_length_ratio: float = 0.5
    # Weight of each quality component; they are normalised to sum to 1.
    weight_retries: float = 0.35
    weight_length: float = 0.30
    weight_self_verification: float = 0.35

    def normalised(self) -> "QualityThresholds":
        total = (
            self.weight_retries
            + self.weight_length
            + self.weight_self_verification
        )
        if total <= 0:
            raise ValueError("quality weights must sum to a positive value")
        return QualityThresholds(
            retry_penalty=self.retry_penalty,
            low_quality_floor=self.low_quality_floor,
            min_output_chars=self.min_output_chars,
            min_length_ratio=self.min_length_ratio,
            weight_retries=self.weight_retries / total,
            weight_length=self.weight_length / total,
            weight_self_verification=self.weight_self_verification / total,
        )


DEFAULT_THRESHOLDS = QualityThresholds().normalised()


# ---------------------------------------------------------------------------
# Task result envelope
# ---------------------------------------------------------------------------

@dataclass
class SelfVerification:
    """Result of the task's own self-verification assertions."""

    assertions: List[Dict[str, Any]] = field(default_factory=list)

    def add(self, name: str, passed: bool, detail: str = "") -> "SelfVerification":
        self.assertions.append({"name": name, "passed": bool(passed), "detail": detail})
        return self

    @property
    def total(self) -> int:
        return len(self.assertions)

    @property
    def passed(self) -> int:
        return sum(1 for a in self.assertions if a["passed"])

    @property
    def ratio(self) -> float:
        if self.total == 0:
            return 1.0
        return self.passed / self.total

    @property
    def all_passed(self) -> bool:
        return self.total > 0 and self.passed == self.total


@dataclass
class TaskResult:
    """Raw signal collected from a single task execution."""

    task_id: str
    task_name: str
    raised: Optional[BaseException] = None
    output: Any = None
    expected_output_chars: Optional[int] = None
    retries: int = 0
    used_fallback: bool = False
    partial: bool = False
    acceptance_criteria: List[Dict[str, Any]] = field(default_factory=list)
    self_verification: SelfVerification = field(default_factory=SelfVerification)
    started_at: float = field(default_factory=time.time)
    finished_at: float = field(default_factory=time.time)
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def duration_s(self) -> float:
        return max(0.0, self.finished_at - self.started_at)


# ---------------------------------------------------------------------------
# Acceptance criteria evaluation
# ---------------------------------------------------------------------------

def evaluate_acceptance_criteria(
    criteria: Sequence[Mapping[str, Any]], result: TaskResult
) -> Dict[str, Any]:
    """Return ``{met, total, unmet}`` for the task's acceptance criteria."""
    total = len(criteria)
    unmet: List[str] = []
    for criterion in criteria:
        name = str(criterion.get("name", "unnamed"))
        check: Optional[Callable[[Any], bool]] = criterion.get("check")
        try:
            if check is None:
                passed = bool(criterion.get("expected", True))
            else:
                passed = bool(check(result.output))
        except Exception as exc:  # a broken criterion is not a pass
            passed = False
            unmet.append(f"{name}: error {exc!r}")
        else:
            if not passed:
                unmet.append(name)
    return {"met": total - len(unmet), "total": total, "unmet": unmet}


# ---------------------------------------------------------------------------
# Quality score
# ---------------------------------------------------------------------------

def output_length_score(result: TaskResult, thresholds: QualityThresholds) -> float:
    """Sanity-check output length; 1.0 means healthy, 0.0 means empty/truncated."""
    output = result.output
    if output is None:
        return 0.0
    if isinstance(output, (str, bytes, bytearray)):
        length = len(output)
    elif isinstance(output, (list, tuple, set, dict)):
        length = len(output)
    else:
        length = len(str(output))

    if length == 0:
        return 0.0

    score = 1.0
    if isinstance(output, str) and length < thresholds.min_output_chars:
        score -= 0.4
    expected = result.expected_output_chars
    if expected and expected > 0:
        ratio = length / expected
        if ratio < thresholds.min_length_ratio:
            score -= max(0.0, 1.0 - ratio)
    return max(0.0, min(1.0, score))


def retry_score(result: TaskResult, thresholds: QualityThresholds) -> float:
    """1.0 for a clean first attempt, decaying by ``retry_penalty`` per retry."""
    if result.retries <= 0:
        return 1.0
    return max(0.0, 1.0 - thresholds.retry_penalty * result.retries)


def self_verification_score(result: TaskResult) -> float:
    return max(0.0, min(1.0, result.self_verification.ratio))


def compute_quality_score(
    result: TaskResult, thresholds: QualityThresholds = DEFAULT_THRESHOLDS
) -> Dict[str, Any]:
    """Compute the 0-1 quality score and its component breakdown."""
    parts = {
        "retries": retry_score(result, thresholds),
        "output_length": output_length_score(result, thresholds),
        "self_verification": self_verification_score(result),
    }
    score = (
        thresholds.weight_retries * parts["retries"]
        + thresholds.weight_length * parts["output_length"]
        + thresholds.weight_self_verification * parts["self_verification"]
    )
    return {
        "quality_score": round(max(0.0, min(1.0, score)), 4),
        "components": {k: round(v, 4) for k, v in parts