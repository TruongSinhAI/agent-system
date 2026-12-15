```python
#!/usr/bin/env python3
"""Soft-failure (near-miss) scorer and CLI.

Grades each task on four axes that are independent of the binary success flag:

  1. latency      -- wall-clock latency vs. the p95 baseline for the task type
  2. retries      -- retry_count > 0
  3. token_cost   -- token cost vs. the median cost for the task type
  4. validation   -- output-validation pass/fail

Each axis contributes a penalty; the composite score is 100 minus the summed
penalties, clamped to [0, 100].  Results are appended to
``metrics/soft_failures.jsonl`` and surfaced through::

    metrics soft-failures --last 7d --threshold 70 --limit 50

which prints the worst-scoring tasks whose composite score is below the
threshold, together with the axis that caused the largest penalty.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

METRICS_DIR = Path(os.environ.get("METRICS_DIR", "metrics"))
SOFT_FAILURES_PATH = METRICS_DIR / "soft_failures.jsonl"
BASELINES_PATH = METRICS_DIR / "task_baselines.json"

# Per-axis penalty weights (must sum to <= 100 so the floor is reachable).
PENALTY_LATENCY = 30.0
PENALTY_RETRIES = 25.0
PENALTY_TOKEN_COST = 20.0
PENALTY_VALIDATION = 25.0

# Multipliers above which an axis is considered "penalized".
LATENCY_P95_MULTIPLIER = 1.0      # latency > p95 baseline
TOKEN_COST_MEDIAN_MULTIPLIER = 1.5  # cost > 1.5x median

# Minimum number of samples required before a baseline is trusted.
MIN_BASELINE_SAMPLES = 5

# Fallback baselines used when history is too thin.
FALLBACK_P95_SECONDS = {"default": 60.0}
FALLBACK_MEDIAN_TOKENS = {"default": 2000.0}


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------

@dataclass
class AxisResult:
    """Outcome of a single scoring axis."""

    name: str
    penalty: float
    observed: Optional[float] = None
    baseline: Optional[float] = None
    detail: str = ""

    def as_dict(self) -> Dict[str, object]:
        return asdict(self)


@dataclass
class SoftFailureRecord:
    """A fully scored task, persisted as one JSONL line."""

    task_id: str
    task_type: str
    timestamp: str
    success: bool
    latency_seconds: float
    retry_count: int
    token_cost: float
    validation_passed: bool
    composite_score: float
    worst_axis: str
    axes: List[AxisResult] = field(default_factory=list)

    def as_dict(self) -> Dict[str, object]:
        return {
            "task_id": self.task_id,
            "task_type": self.task_type,
            "timestamp": self.timestamp,
            "success": self.success,
            "latency_seconds": self.latency_seconds,
            "retry_count": self.retry_count,
            "token_cost": self.token_cost,
            "validation_passed": self.validation_passed,
            "composite_score": round(self.composite_score, 2),
            "worst_axis": self.worst_axis,
            "axes": [a.as_dict() for a in self.axes],
        }


# --------------------------------------------------------------------------
# Baselines
# --------------------------------------------------------------------------

def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (len(ordered) - 1) * pct
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    frac = rank - low
    return ordered[low] * (1 - frac) + ordered[high] * frac


def compute_baselines(records: Iterable[Dict[str, object]]) -> Dict[str, Dict[str, float]]:
    """Derive per-task-type p95 latency and median token cost from history."""
    latencies: Dict[str, List[float]] = {}
    costs: Dict[str, List[float]] = {}
    for rec in records:
        ttype = str(rec.get("task_type", "default"))
        lat = rec.get("latency_seconds")
        cost = rec.get("token_cost")
        if lat is not None:
            latencies.setdefault(ttype, []).append(float(lat))
        if cost is not None:
            costs.setdefault(ttype, []).append(float(cost))

    baselines: Dict[str, Dict[str, float]] = {}
    for ttype in set(latencies) | set(costs):
        entry: Dict[str, float] = {}
        lats = latencies.get(ttype, [])
        csts = costs.get(ttype, [])
        if len(lats) >= MIN_BASELINE_SAMPLES:
            entry["p95_latency"] = _percentile(lats, 0.95)
        else:
            entry["p95_latency"] = FALLBACK_P95_SECONDS.get("default", 60.0)
        if len(csts) >= MIN_BASELINE_SAMPLES:
            entry["median_tokens"] = float(statistics.median(csts))
        else:
            entry["median_tokens"] = FALLBACK_MEDIAN_TOKENS.get("default", 2000.0)
        entry["samples"] = float(max(len(lats), len(csts)))
        baselines[ttype] = entry
    return baselines


def load_baselines(path: Path = BASELINES_PATH) -> Dict[str, Dict[str, float]]:
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data.get("baselines", data) or {}
    except (json.JSONDecodeError, OSError):
        return {}


def save_baselines(baselines: Dict[str, Dict[str, float]], path: Path = BASELINES_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump({"generated_at": _now_iso(), "baselines": baselines}, fh, indent=2, sort_keys=True)
    tmp.replace(path)


# --------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------

def score_latency(latency: float, p95: float) -> AxisResult:
    if p95 <= 0:
        return AxisResult("latency", 0.0, latency, p95, "no baseline")
    if latency > p95 * LATENCY_P95_MULTIPLIER:
        overrun = latency / p95
        penalty = min(PENALTY_LATENCY, PENALTY_LATENCY * min(overrun, 3.0) / 2.0)
        return AxisResult(
            "latency",
            round(penalty, 2),
            latency,
            round(p95, 3),
            f"latency {latency:.2f}s exceeds p95 {p95:.2f}s ({overrun:.2f}x)",
        )
    return AxisResult("latency", 0.0, latency, round(p95, 3), "within p95")


def score_retries(retry_count: int) -> AxisResult:
    if retry_count > 0:
        penalty = min(PENALTY_RETRIES, PENALTY_RETRIES * retry_count / 2.0)
        return AxisResult(
            "retries",
            round(penalty, 2),
            float(retry_count),
            0.0,
            f"{retry_count} retr{'y' if retry_count == 1 else 'ies'} recorded",
        )
    return AxisResult("retries", 0.0, 0.0, 0.0, "no