Graded outcome scorer for the task runner.

Replaces the binary success flag with a 0-1 `quality_score` derived from:

  (a) artifact quality   - non-empty, schema-valid output
  (b) repair pressure    - retry / repair count for the task
  (c) latency            - wall clock vs. the p95 for that task type
  (d) cost               - token spend vs. the median for that task type
  (e) assurance          - self-reported confidence and verification step

Every metrics record now carries `quality_score` next to `success`, and any
task scoring below `--min-quality` (default 0.7) is logged as `degraded`
instead of being silently counted as a success.

On top of that, a self-critique pass grades each completed task 1-5 against a
rubric (completeness, tool efficiency, parameter fit) using a cheap model call.
The critique is persisted alongside the outcome in the `base.jsonl` record. To
bound cost it only runs on a random 10% sample by default (`--sample-rate`) and
skips any task that finished in under 500ms.
"""

from __future__ import annotations

import argparse
import json
import math
import random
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
# Self-critique configuration
# --------------------------------------------------------------------------
CRITIQUE_SAMPLE_RATE_DEFAULT = 0.10   # only 10% of tasks are critiqued
CRITIQUE_MIN_LATENCY_S = 0.5          # skip tasks that finished in under 500ms
CRITIQUE_RUBRIC = ("completeness", "tool_efficiency", "parameter_fit")
CRITIQUE_SCALE = (1, 5)
CHEAP_CRITIQUE_MODEL = "cheap-judge-mini"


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
# Self-critique
# --------------------------------------------------------------------------
@dataclass
class Critique:
    """1-5 rubric grade produced by the cheap judge model."""

    score: float
    rubric: Dict[str, float] = field(default_factory=dict)
    model: str = CHEAP_CRITIQUE_MODEL
    sampled: bool = True
    skipped_reason: Optional[str] = None

    def to_record(self) -> Dict[str, Any]:
        return {
            "critique_score": self.score,
            "critique_rubric": self.rubric,
            "critique_model": self.model,
            "critique_sampled": self.sampled,
            "critique_skipped": self.skipped_reason,
        }


def _clamp_grade(value: float) -> float:
    lo, hi = CRITIQUE_SCALE
    return float(round(min(max(float(value), lo), hi), 2))


def default_critique_fn(outcome: Outcome) -> Dict[str, float]:
    """Cheap-model stand-in: derives rubric grades from the observable trace.

    Real deployments inject a small judge model here; the signature is kept
    identical so the swap is a one-line change.
    """
    completeness = 5.0 if outcome.artifact else 1.0
    if outcome.artifact and outcome.error:
        completeness = 3.0
    tool_efficiency = 5.0 - min(outcome.retries, 4) * 1.0
    parameter_fit = 