"""Graded outcome scorer for the task runner.

Replaces the binary success flag with a 0-1 `quality_score` derived from:

  (a) artifact quality   - non-empty, schema-valid output
  (b) repair pressure    - retry / repair count for the task
  (c) latency            - wall clock vs. the p95 for that task type
  (d) cost               - token spend vs. the median for that task type
  (e) assurance          - self-reported confidence and verification step

Every metrics record now carries `quality_score` next to `success`, and any
task scoring below `--min-quality` (default 0.7) is logged as `degraded`
instead of being silently counted as a success.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from dataclasses import dataclass, field, asdict
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

DEFAULT_MIN_QUALITY = 0.7
WEIGHTS = {
    "artifact": 0.40,
    "retries": 0.15,
    "latency": 0.15,
    "cost": 0.15,
    "assurance": 0.15,
}
RETRY_BUDGET = 3
LATENCY_RATIO_FLOOR = 0.25  # score at which latency stops decaying
COST_RATIO_FLOOR = 0.25


# --------------------------------------------------------------------------
# Baselines
# --------------------------------------------------------------------------
@dataclass
class Baseline:
    """Per-task-type reference statistics used to normalise latency and cost."""

    p95_latency_s: float
    median_tokens: float

    @staticmethod
    def from_samples(latencies: Sequence[float], token_counts: Sequence[float]) -> "Baseline":
        lat = sorted(latencies)
        if not lat:
            raise ValueError("baseline requires at least one latency sample")
        idx = min(len(lat) - 1, int(math.ceil(0.95 * len(lat))) - 1)
        return Baseline(
            p95_latency_s=max(lat[idx], 1e-9),
            median_tokens=max(statistics.median(token_counts) if token_counts else 1.0, 1.0),
        )


# --------------------------------------------------------------------------
# Component scores
# --------------------------------------------------------------------------
def artifact_score(artifact: Any, validator: Optional[Callable[[Any], bool]] = None) -> float:
    """(a) 1.0 for a non-empty, schema-valid artifact; graded down otherwise."""
    if artifact is None:
        return 0.0
    if isinstance(artifact, (str, bytes, list, dict, tuple, set)):
        if len(artifact) == 0:
            return 0.0
    if validator is None:
        return 1.0
    try:
        return 1.0 if validator(artifact) else 0.25
    except Exception:
        return 0.0


def retry_score(retries: int) -> float:
    """(b) 1.0 for a clean run, decaying to 0 at the retry budget."""
    if retries <= 0:
        return 1.0
    return max(0.0, 1.0 - retries / RETRY_BUDGET)


def latency_score(latency_s: float, baseline: Baseline) -> float:
    """(c) 1.0 at or under the p95, decaying toward 0 at 4x the p95."""
    ratio = latency_s / baseline.p95_latency_s
    if ratio <= 1.0:
        return 1.0
    return max(0.0, 1.0 - (ratio - 1.0) / (1.0 - LATENCY_RATIO_FLOOR) * 0.75)


def cost_score(tokens: float, baseline: Baseline) -> float:
    """(d) 1.0 at or under the median, decaying toward 0 at 4x the median."""
    ratio = tokens / baseline.median_tokens
    if ratio <= 1.0:
        return 1.0
    return max(0.0, 1.0 - (ratio - 1.0) / (1.0 - COST_RATIO_FLOOR) * 0.75)


def assurance_score(confidence: Optional[float], verified: bool) -> float:
    """(e) blends self-reported confidence with the verification step."""
    conf = 1.0 if confidence is None else min(max(confidence, 0.0), 1.0)
    return round(0.6 * conf + 0.4 * (1.0 if verified else 0.0), 6)


# --------------------------------------------------------------------------
# Scorer
# --------------------------------------------------------------------------
@dataclass
class Outcome:
    task_id: str
    task_type: str
    success: bool
    artifact: Any = None
    retries: int = 0
    latency_s: float = 0.0
    tokens: float = 0.0
    confidence: Optional[float] = None
    verified: bool = False
    error: Optional[str] = None


@dataclass
class ScoredOutcome:
    task_id: str
    task_type: str
    success: bool
    quality_score: float
    status: str
    components: Dict[str, float] = field(default_factory=dict)
    error: Optional[str] = None

    def to_metrics(self) -> Dict[str, Any]:
        rec = asdict(self)
        rec["event"] = "task_outcome"
        return rec


class GradedOutcomeScorer:
    def __init__(
        self,
        baselines: Mapping[str, Baseline],
        validators: Optional[Mapping[str, Callable[[Any], bool]]] = None,
        min_quality: float = DEFAULT_MIN_QUALITY,
        weights: Optional[Mapping[str, float]] = None,
        sink: Callable[[Dict[str, Any]], None] = print,
    ) -> None:
        self.baselines = dict(baselines)
        self.validators = dict(validators or {})
        self.min_quality = min_quality
        self.weights = dict(weights or WEIGHTS)
        self.sink = sink
        self.degraded_count = 0
        self.success_count = 0

    def default_baseline(self, task_type: str) -> Baseline:
        return self.baselines.get(task_type, Baseline(p95_latency_s=30.0, median_tokens=2000.0))

    def score(self, outcome: Outcome) -> ScoredOutcome:
        base = self.default_baseline(outcome.task_type)
        validator = self.validators.get(outcome.task_type)

        components = {
            "artifact": artifact_score(outcome.artifact, validator),
            "retries": retry_score(outcome.retries),
            "latency": latency_score(outcome.latency_s, base),
            "cost": cost_score(outcome.tokens, base),
            "assurance": assurance_score(outcome.confidence, outcome.verified),
        }

        total_w = sum(self.weights.values()) or 1.0
        raw = sum(self.weights[k] * components[k] for k in components) / total_w

        # A failed run can never score above the degraded threshold.
        quality = round(min(raw, 1.0), 4)
        if not outcome.success:
            quality = min(quality, self.min_quality - 1e-4)

        if not outcome.success:
            status = "failed"
        elif quality < self.min_quality:
            status = "degraded"
        else:
            status = "success"

        if status == "success":
            self.success_count += 1
        elif status == "degraded":
            self.degraded_count += 1

        return ScoredOutcome(
            task_id=outcome.task_id,
            task_type=outcome.task_type,
            success=outcome.success,
            quality_score=quality,
            status=status,
            components=components,
            error=outcome.error,
