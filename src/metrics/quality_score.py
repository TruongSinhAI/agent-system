"""Multi-dimensional task outcome scoring for the agent harness.

Adds four sub-scores per task alongside the existing binary ``success`` flag:

    completeness      did every stated sub-requirement get an addressed output block?
    verification      was the result checked by an independent mechanism?
    efficiency        tokens / latency / tool-calls vs. rolling median for task_class
    revision_count    how many times the task was re-run or edited afterwards

Sub-scores are persisted to the metrics table and surfaced through:

    metrics report --window 7d
    Dashboard > Outcome Quality  (4 sparklines over 14d + cost/successful-task trend)

The binary ``success`` flag is additionally superseded by a five-axis quality
scorer (:func:`score_task`) which returns a normalized :class:`QualityScore`:

    outcome_validity        did the output pass a schema / assertion check?
    efficiency              tokens and wall-clock vs. the playbook baseline from the KB
    retries                 self-corrections before success (normalized, 1.0 == none)
    first_pass_resolution   did it succeed without human escalation?
    cost_ratio              actual cost / expected cost

    composite = 0.4*outcome + 0.2*efficiency + 0.2*first_pass
              + 0.1*(1 - retries) + 0.1*cost_ratio

Every score is appended to ``metrics/quality_history.parquet`` and the daily
report surfaces ``mean_quality_7d`` and ``quality_p10``.

Per-task quality score (separate from the binary success flag)
--------------------------------------------------------------

:func:`task_quality_score` returns a float in ``[0.0, 1.0]``:

    score = 0.4*first_attempt_success
          + 0.2*latency_percentile
          + 0.2*token_efficiency
          + 0.2*output_verification

It is exposed on the dashboard as the ``TaskQualityTrend`` widget, which plots
the rolling 24h mean of the score alongside the existing success-rate line, and
is filtered by the report generator's ``--quality-threshold`` flag (default
``0.7``), which lists tasks that passed ``success`` but scored below the
threshold.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

SCHEMA_VERSION = 2

# --------------------------------------------------------------------------- #
# Weights
# --------------------------------------------------------------------------- #

COMPOSITE_WEIGHTS = {
    "completeness": 0.35,
    "verification": 0.25,
    "efficiency": 0.15,
    "revision": 0.25,
}

EFFICIENCY_WEIGHTS = {"tokens": 0.40, "latency": 0.35, "tool_calls": 0.25}

REVISION_PENALTY = 0.12

# Weights for the per-task quality score (independent of the binary flag).
QUALITY_WEIGHTS = {
    "first_attempt_success": 0.40,
    "latency_percentile": 0.20,
    "token_efficiency": 0.20,
    "output_verification": 0.20,
}

DEFAULT_QUALITY_THRESHOLD = 0.7

# Rolling window used by the TaskQualityTrend widget.
QUALITY_TREND_WINDOW = timedelta(hours=24)

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _clamp(value: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, value))


def _safe_div(numerator: float, denominator: float, default: float = 1.0) -> float:
    if denominator in (0, 0.0):
        return default
    return numerator / denominator


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = _clamp(pct, 0.0, 1.0) * (len(ordered) - 1)
    low = int(math.floor(rank))
    high = int(math.ceil(rank))
    if low == high:
        return float(ordered[low])
    frac = rank - low
    return float(ordered[low] * (1 - frac) + ordered[high] * frac)


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #


@dataclass
class TaskRecord:
    task_id: str
    task_class: str
    started_at: datetime
    finished_at: datetime
    success: bool
    tokens: int = 0
    tool_calls: int = 0
    retries: int = 0
    cost: float = 0.0
    expected_cost: float = 0.0
    first_attempt_success: bool = False
    latency_percentile: float = 0.0
    token_efficiency: float = 0.0
    output_verification: bool = False
    completeness: float = 0.0
    verification: float = 0.0
    efficiency: float = 0.0
    revision_count: int = 0

    @property
    def latency_s(self) -> float:
        return max(0.0, (self.finished_at - self.started_at).total_seconds())

    @property
    def ts(self) -> datetime:
        return self.finished_at


@dataclass
class QualityScore:
    outcome_validity: float
    efficiency: float
    retries: float
    first_pass_resolution: float
    cost_ratio: float
    composite: float

    def as_dict(self) -> dict[str, float]:
        return asdict(self)


@dataclass
class TaskQuality:
    """Result of :func:`task_quality_score` for a single task."""

    task_id: str
    score: float
    components: dict[str, float]
    passed_success: bool
    below_threshold: bool
    threshold: float

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------- #
# Scoring
# --------------------------------------------------------------------------- #


def score_task(record: TaskRecord, baseline_tokens: int = 0) -> QualityScore:
    outcome = 1.0 if record.output_verification else 0.0
    baseline = baseline_tokens or max(record.tokens, 1)
    efficiency = _clamp(_safe_div(baseline, record.tokens or 1, 1.0))
    retries = _clamp(1.0 - REVISION_PENALTY * record.retries)
    first_pass = 1.0 if (record.success and record.retries == 0) else 0.0
    cost_ratio = _clamp(_safe_div(record.expected_cost, record.cost, 1.0))
    composite = (
        0.4 * outcome
        + 0.2 * efficiency
        + 0.2 * first_pass
        + 0.1 * retries
        + 0.1 * cost_ratio
    )
    return QualityScore(
        outcome_validity=outcome,
        efficiency=efficiency,
        retries=retries,
        first_pass_resolution=first_pass,
        cost_ratio=cost_ratio,
        composite=_clamp(composite),
    )


def task_quality_score(
    record: TaskRecord,
    threshold: float = DEFAULT_QUALITY_THRESHOLD,
) -> TaskQuality:
    """Score a single task on the four quality axes.

    ``score = 0.4*first_attempt_success + 0.2*latency_percentile
             + 0.2*token_efficiency + 0.2*output_verification``

    The score is deliberately independent of the binary ``success`` flag so a
    task can succeed and still score poorly.
    """
    components = {
        "first_attempt_success": 1.0 if record.first_attempt_success else 0.0,
        "latency_percentile": _clamp(record.latency_percentile),
        "token_efficiency": _clamp(record.token_efficiency),