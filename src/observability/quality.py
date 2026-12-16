```python
"""Quality-scoring layer for task execution.

The binary success flag answers "did the task finish?" but not "did it finish
*well*".  This module grades every task on axes the success flag ignores:

  * latency vs. the p95 baseline for that task type
  * token / cost per task vs. the baseline for that task type
  * retry count within the task
  * human override / edit distance when the output was modified downstream
  * self-reported confidence (and its calibration against the outcome)

Records are emitted as JSON lines to ``metrics/quality.jsonl`` and can be
aggregated by the ``quality report --window 7d`` CLI, which prints per-task-type
quartiles plus a "silently degraded" list (success=true but score in the bottom
decile).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

DEFAULT_METRICS_PATH = Path("metrics") / "quality.jsonl"

# --------------------------------------------------------------------------
# Scoring configuration
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Weights:
    """Relative importance of each quality axis.  Must sum to ~1.0."""

    latency: float = 0.30
    cost: float = 0.20
    retries: float = 0.15
    override: float = 0.20
    confidence: float = 0.15

    def normalized(self) -> "Weights":
        total = (
            self.latency + self.cost + self.retries + self.override + self.confidence
        )
        if total <= 0:
            return Weights()
        return Weights(
            self.latency / total,
            self.cost / total,
            self.retries / total,
            self.override / total,
            self.confidence / total,
        )


@dataclass(frozen=True)
class Baseline:
    """Per-task-type reference points used to turn raw numbers into ratios."""

    p95_latency_ms: float
    cost_per_task_usd: float

    def as_dict(self) -> Dict[str, float]:
        return {
            "p95_latency_ms": self.p95_latency_ms,
            "cost_per_task_usd": self.cost_per_task_usd,
        }


DEFAULT_BASELINES: Dict[str, Baseline] = {
    "default": Baseline(p95_latency_ms=45_000.0, cost_per_task_usd=0.12),
    "chat": Baseline(p95_latency_ms=8_000.0, cost_per_task_usd=0.02),
    "code_gen": Baseline(p95_latency_ms=120_000.0, cost_per_task_usd=0.35),
    "retrieval": Baseline(p95_latency_ms=5_000.0, cost_per_task_usd=0.01),
    "review": Baseline(p95_latency_ms=60_000.0, cost_per_task_usd=0.20),
}


def baseline_for(task_type: str, overrides: Optional[Mapping[str, Baseline]] = None) -> Baseline:
    table = {**DEFAULT_BASELINES, **(overrides or {})}
    return table.get(task_type, table["default"])


# --------------------------------------------------------------------------
# Axis scorers -- each returns a value in [0.0, 1.0]
# --------------------------------------------------------------------------


def _decay(ratio: float, good: float, bad: float) -> float:
    """1.0 at or below ``good``, 0.0 at or above ``bad``, linear in between."""
    if ratio <= good:
        return 1.0
    if ratio >= bad:
        return 0.0
    return (bad - ratio) / (bad - good)


def score_latency(latency_ms: float, p95_ms: float) -> float:
    """Latency relative to the p95 baseline for the task type."""
    if p95_ms <= 0:
        return 1.0
    return _decay(latency_ms / p95_ms, good=0.75, bad=2.0)


def score_cost(cost_usd: float, baseline_usd: float) -> float:
    """Token/cost per task relative to the baseline for the task type."""
    if baseline_usd <= 0:
        return 1.0
    return _decay(cost_usd / baseline_usd, good=0.80, bad=2.5)


def score_retries(retries: int) -> float:
    """Penalise in-task retries; the first retry is cheap, later ones are not."""
    table = {0: 1.0, 1: 0.70, 2: 0.40, 3: 0.15}
    if retries in table:
        return table[retries]
    return max(0.0, 0.15 - 0.05 * (retries - 3))


def score_override(overridden: bool, edit_ratio: float) -> float:
    """Human override / downstream edit distance.

    ``edit_ratio`` is edit_distance normalized by output length, so a full
    rewrite scores 0 and a one-character typo scores ~1.
    """
    if not overridden:
        return 1.0
    ratio = max(0.0, min(1.0, edit_ratio))
    return max(0.0, 1.0 - ratio)


def score_confidence(confidence: float, success