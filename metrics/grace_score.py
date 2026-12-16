```python
"""grace.py — grace score module.

Supplements the saturated binary success rate with a graded quality signal.

grace = weighted composite of four normalized sub-scores:

  1. retries   — retry count before success (0 retries = full credit)
  2. latency   — observed latency vs. the p50 baseline for that task signature
  3. cost      — tokens / dollars vs. the median for that task signature
  4. override  — human-override flag or normalized edit distance if the
                 output was modified post-hoc

Per-task grace values are appended to ``logs/metrics.jsonl``.  The CLI
surface is:

    system report --grace --window 7d

which prints the 10 worst-scoring tasks in the window together with the
dominant contributing factor.  Tasks with grace < 0.6 are flagged
``silent_failure`` even though they returned success.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import statistics
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

METRICS_PATH = Path(os.environ.get("GRACE_METRICS", "logs/metrics.jsonl"))

# Weights sum to 1.0.  Override dominates because a human rewriting the
# output is the strongest available evidence that "success" was a lie.
WEIGHTS: Dict[str, float] = {
    "retries": 0.20,
    "latency": 0.25,
    "cost": 0.25,
    "override": 0.30,
}

# Grace below this threshold marks a task as a silent failure.
SILENT_FAILURE_THRESHOLD = 0.6

# Sub-score floors: a sub-score never drops below this, so a single
# catastrophic dimension cannot zero out the whole composite.
SUBSCORE_FLOOR = 0.05

DEFAULT_WINDOW = "7d"
DEFAULT_TOP_N = 10

FACTOR_LABELS = {
    "retries": "retry churn",
    "latency": "latency vs. p50",
    "cost": "cost vs. median",
    "override": "human override / edit distance",
}


# --------------------------------------------------------------------------
# Task signatures
# --------------------------------------------------------------------------


def task_signature(task: Dict[str, Any]) -> str:
    """Stable signature for a task: (tool/agent, normalized prompt shape).

    The prompt shape is a length bucket plus a coarse token-trigram hash so
    that near-identical tasks share a baseline while unrelated ones do not.
    """
    tool = str(task.get("tool") or task.get("agent") or "unknown")
    prompt = str(task.get("prompt") or task.get("input") or "")
    bucket = min(12, max(1, len(prompt) // 256))
    tokens = [t for t in prompt.lower().split() if t][:64]
    trigrams = " ".join(
        " ".join(tokens[i : i + 3]) for i in range(0, max(0, len(tokens) - 2), 3)
    )
    digest = hashlib.sha1(trigrams.encode("utf-8")).hexdigest()[:10]
    return f"{tool}:{bucket}:{digest}"


# --------------------------------------------------------------------------
# Sub-score normalizers
# --------------------------------------------------------------------------


def retries_subscore(retries: int) -> float:
    """0 retries -> 1.0, decaying geometrically; 5+ retries -> floor."""
    if retries <= 0:
        return 1.0
    return max(SUBSCORE_FLOOR, math.pow(0.5, retries))


def latency_subscore(latency_ms: float, p50_ms: Optional[float]) -> float:
    """Ratio-based: at or below p50 is full credit, 4x p50 is the floor."""
    if not p50_ms or p50_ms <= 0:
        return 0.75  # no baseline yet; neutral-to-lenient
    ratio = latency_ms / p50_ms
    if ratio <= 1.0:
        return 1.0
    return max(SUBSCORE_FLOOR, 1.0 / ratio)


def cost_subscore(cost: float, median_cost: Optional[float]) -> float:
    """Ratio-based against the signature median cost."""
    if median_cost is None or median_cost <= 0:
        return 0.75
    ratio = cost / median_cost
    if ratio <= 1.0:
        return 1.0
    return max(SUBSCORE_FLOOR, 1.0 / ratio)


def override_subscore(
    overridden: bool, edit_distance: int, output_len: int
) -> float:
    """Human override is near-total loss; pure edit distance decays."""
    if overridden:
        return SUBSCORE_FLOOR
    if not output_len:
        return 1.0 if not edit_distance else 0.5
    norm = min(1.0, edit_distance / max(1, output_len))
    if norm == 0.0:
        return 1.0
    return max(SUBSCORE_FLOOR, 1.0 - norm)


# --------------------------------------------------------------------------
# Grace record
# --------------------------------------------------------------------------


@dataclass
class GraceRecord:
    ts: str
    task_id: str
    signature: str
    success: bool
    retries: int
    latency_ms: float
    cost: float
    overridden: bool
    edit_distance: int
    output_len: int
    sub_scores: Dict[str, float] = field(default_factory=dict)
    grace: float = 0.0
    dominant: str = ""
    silent_failure: bool = False

    def to_json(self) -> Dict[str, Any]:
        return asdict(self)


def score_record(
    *,
    retries: int,
    latency_ms: float,
    cost: float,
    overridden: bool,
    edit_distance: int,
    output_len: int,
    p50_ms: Optional[float],
    median_cost: Optional[float],
) -> Tuple[Dict[str, float], float, str]:
    subs = {
        "retries": retries_subscore(retries),
        "latency": latency_subscore(latency_ms, p50_ms),
        "cost": cost_subscore(cost, median_cost),
        "override": override_subscore(overridden, edit_distance, output_len),
    }
    total_weight = sum(WEIGHTS.values()) or 1.0
    grace = sum(subs[k] * WEIGHTS[k] for k in WEIGHTS) / total_weight
    grace = round(min(1.0, max(0.0, grace)), 4)
    dominant = min(subs, key=lambda k: subs[k])
    return subs, grace, dominant


# --------------------------------------------------------------------------
# Baselines
# --------------------------------------------------------------------------


class BaselineStore:
    """Rolling p50 latency / median cost per task signature."""

    def __init__(self, path: Path):
        self.path = path
        self._latency: Dict[str, List[float]] = {}
        self._cost: Dict[str, List[float]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            with self.path.open() as fh:
                blob = json.load(fh)
            self._latency = {k: list(v) for k, v in blob.get("latency", {}).items()}
            self._cost = {k: list(v) for k, v in blob.get("cost", {}).items()}
        except (json.JSONDecodeError, OSError, ValueError):
            self._latency, self._cost = {}, {}

    def observe(self, signature: str, latency_ms: float, cost: float) -> None:
        self._latency.setdefault(signature, []).append(latency_ms)
        self._cost.setdefault(signature, []).append(cost)
