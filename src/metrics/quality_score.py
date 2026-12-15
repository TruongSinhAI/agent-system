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

Near-miss detector
------------------

:func:`near_miss_score` grades every task 0-100 on five axes, independent of
the binary ``success`` flag:

    output_validation   did the output pass its schema / assertion check?
    retries             self-corrections before the task settled
    latency             wall-clock vs. the task-type p95 (full marks at/below p95)
    tool_calls          tool-call count vs. the task-type median
    output_integrity    non-empty and not truncated

    score = 100 * (0.35*output_validation + 0.15*retries + 0.20*latency
                   + 0.15*tool_calls + 0.15*output_integrity)

Any task scoring below :data:`NEAR_MISS_THRESHOLD` (70) is flagged
``degraded`` even when it is marked successful, and is appended to the
``near_misses`` log (``metrics/near_misses.jsonl`` plus the ``near_misses``
SQLite table). Near misses are surfaced with:

    metrics near-misses --last 7d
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
# Near-miss detector
# --------------------------------------------------------------------------- #

NEAR_MISS_WEIGHTS = {
    "output_validation": 0.35,
    "retries": 0.15,
    "latency": 0.20,
    "tool_calls": 0.15,
    "output_integrity": 0.15,
}

# Tasks scoring below this (0-100) are degraded, successful or not.
NEAR_MISS_THRESHOLD = 70.0

# Per-retry deduction applied to the retries axis.
NEAR_MISS_RETRY_PENALTY = 0.25

# Truncated output loses this fraction of the output_integrity axis.
NEAR_MISS_TRUNCATION_PENALTY = 0.5

NEAR_MISS_LOG = os.path.join("metrics", "near_misses.jsonl")

_WINDOW_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$", re.IGNORECASE)

_WINDOW_UNITS = {
    "s": "seconds",
    "m": "