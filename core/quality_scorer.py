"""Post-task quality scoring.

Runs on completed tasks and emits a 0-1 score per task from four cheap
signals:

  (a) retry / self-correction   -- did the task need any retry?
  (b) schema compliance         -- was output length/format within the
                                   schema declared by the task?
  (c) downstream consumption    -- did a downstream task consume the
                                   output without rework?
  (d) LLM judge (optional)      -- run on a 10% random sample only.

The score is persisted as ``task.quality_score`` and exposed in logs.
A ``true success rate`` metric (tasks with ``quality_score >= 0.8``) is
reported alongside the raw success rate.
"""

from __future__ import annotations

import json
import logging
import random
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

logger = logging.getLogger("tasks.quality")

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

QUALITY_WEIGHTS: Dict[str, float] = {
    "no_retry": 0.30,
    "schema_compliant": 0.30,
    "consumed_without_rework": 0.30,
    "judge": 0.10,
}

JUDGE_SAMPLE_RATE = 0.10
TRUE_SUCCESS_THRESHOLD = 0.8


# --------------------------------------------------------------------------
# Signals
# --------------------------------------------------------------------------


@dataclass
class QualitySignals:
    """The four cheap signals for a single completed task."""

    retried: bool = False
    schema_compliant: bool = True
    consumed_without_rework: bool = True
    judge_score: Optional[float] = None  # 0-1, None when not sampled

    def as_dict(self) -> Dict[str, Any]:
        return {
            "retried": self.retried,
            "schema_compliant": self.schema_compliant,
            "consumed_without_rework": self.consumed_without_rework,
            "judge_score": self.judge_score,
        }


def _schema_compliant(task: Any, output: Any) -> bool:
    """Check output length/format against the schema declared by the task."""
    schema = getattr(task, "schema", None) or getattr(task, "output_schema", None)
    if not schema:
        return True
    max_len = schema.get("max_length")
    min_len = schema.get("min_length")
    fmt = schema.get("format")
    text = output if isinstance(output, str) else json.dumps(output, default=str)
    if max_len is not None and len(text) > max_len:
        return False
    if min_len is not None and len(text) < min_len:
        return False
    if fmt == "json":
        try:
            json.loads(text)
        except (TypeError, ValueError):
            return False
    return True


# --------------------------------------------------------------------------
# LLM judge (10% sample)
# --------------------------------------------------------------------------

JudgeFn = Callable[[Any, Any], float]


def _default_judge(task: Any, output: Any) -> float:
    """Placeholder judge; replace with an LLM call in production."""
    return 0.9


# --------------------------------------------------------------------------
# Scorer
# --------------------------------------------------------------------------


class QualityScorer:
    def __init__(
        self,
        judge_fn: JudgeFn = _default_judge,
        sample_rate: float = JUDGE_SAMPLE_RATE,
        seed: Optional[int] = None,
        threshold: float = TRUE_SUCCESS_THRESHOLD,
    ) -> None:
        self.judge_fn = judge_fn
        self.sample_rate = sample_rate
        self.rng = random.Random(seed)
        self.threshold = threshold

    def _sampled_for_judge(self, task_id: Any) -> bool:
        return self.rng.random() < self.sample_rate

    def score(self, task: Any, output: Any = None) -> float:
        signals = self.collect(task, output)
        return self.score_from_signals(signals)

    def collect(self, task: Any, output: Any = None) -> QualitySignals:
        out = output if output is not None else getattr(task, "output", None)
        task_id = getattr(task, "id", None)
        judge = None
        if self._sampled_for_judge(task_id):
            try:
                judge = float(self.judge_fn(task, out))
            except Exception as exc:  # judge is optional; never fail a task
                logger.warning("judge failed for task %s: %s", task_id, exc)
                judge = None
        return QualitySignals(
            retried=bool(getattr(task, "retried", False) or getattr(task, "retries", 0)),
            schema_compliant=_schema_compliant(task, out),
            consumed_without_rework=bool(
                getattr(task, "consumed_without_rework", True)
            ),
            judge_score=judge,
        )

    def score_from_signals(self, s: QualitySignals) -> float:
        parts: List[tuple[str, float]] = [
            ("no_retry", 1.0 if not s.retried else 0.0),
            ("schema_compliant", 1.0 if s.schema_compliant else 0.0),
            ("consumed_without_rework", 1.0 if s.consumed_without_rework else 0.0),
        ]
        if s.judge_score is not None:
            parts.append(("judge", max(0.0, min(1.0, s.judge_score))))
        total_w = sum(QUALITY_WEIGHTS[k] for k, _ in parts)
        score = sum(QUALITY_WEIGHTS[k] * v for k, v in parts) / total_w if total_w else 0.0
        return round(max(0.0, min(1.0, score)), 4)


# --------------------------------------------------------------------------
# Persistence + logging
# --------------------------------------------------------------------------


def record_quality(task: Any, scorer: QualityScorer, output: Any = None) -> float:
    """Score a completed task, persist it on the task, and log it."""
    signals = scorer.collect(task, output)
    score = scorer.score_from_signals(signals)
    setattr(task, "quality_score", score)
    logger.info(
        "task_quality task_id=%s score=%.4f retried=%s schema_ok=%s "
        "downstream_ok=%s judged=%s",
        getattr(task, "id", None),
        score,
        signals.retried,
        signals.schema_compliant,
        signals.consumed_without_rework,
        signals.judge_score is not None,
    )
    return score


# --------------------------------------------------------------------------
# Metrics: raw success rate vs. true success rate
# --------------------------------------------------------------------------


@dataclass
class QualityReport:
    total: int = 0
    raw_successes: int = 0
    true_successes: int = 0
    scored: int = 0
    score_sum: float = 0.0
    judged: int = 0
    threshold: float = TRUE_SUCCESS_THRESHOLD
    by_task: Dict[Any, float] = field(default_factory=dict)

    @property
    def raw_success_rate(self) -> float:
        return self.raw_successes / self.total if self.total else 0.0

    @property
    def true_success_rate(self) -> float:
        return self.true_successes / self.total if self.total else 0.0

    @property
    def mean_quality_score(self) -> float:
        return self.score_sum / self.scored if self.scored else 0.0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "total": self.total,
            "raw_success_rate": round(self.raw_success_rate, 4),
            "true_success_rate": round(self.true_success_rate, 4),
            "mean_quality_score": round(self