#!/usr/bin/env python3
"""
Task quality metrics.

Adds a soft-failure detector to the task runner: every task is scored 0-100 on
three axes -- completeness (were the expected outputs produced?), rework (was
the task retried / re-prompted?) and human_correction (did a user edit the
result?).  The score is emitted as `quality_score` next to the existing
success/fail flag in the daily metrics log, and a new subcommand

    metrics quality --since 7d

reports the mean, the p10 tail and the 20 lowest-scoring tasks (with their
input_signature) over an arbitrary lookback window.

On top of that this module carries a quality + latency layer so that
`success` is no longer the only signal a task emits.  Per task it records

    quality_score      0..1, from output validation checks / self-critique
    latency_ms         wall-clock cost of the task
    retry_count        internal retries that never surfaced as a failure
    tool_call_count    number of tool invocations the task made

The daily report publishes p50/p95/p99 latency and the mean quality_score
alongside success_rate, and counts `near_miss` (retry_count > 0 or
quality_score < 0.7).  near_miss is the leading indicator: it replaces
failed_tasks as the trigger for investigation.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------- #
# Scoring model
# --------------------------------------------------------------------------- #

WEIGHTS = {
    "completeness": 50,       # expected outputs present
    "rework": 25,             # retries / re-prompts
    "human_correction": 25,   # user edited the result
}

# Points retained for a given number of retries / re-prompts.
REWORK_TABLE = {0: 1.00, 1: 0.72, 2: 0.40, 3: 0.16}
REWORK_FLOOR = 0.04

# Points retained for a given fraction of the result that a human rewrote.
EDIT_TABLE = [(0.00, 1.00), (0.10, 0.72), (0.35, 0.40), (0.70, 0.16)]
EDIT_FLOOR = 0.04

# --------------------------------------------------------------------------- #
# Quality + latency layer
# --------------------------------------------------------------------------- #

# A task is a near miss when it needed an invisible retry or when the
# validator / self-critique was not confident enough.
NEAR_MISS_QUALITY_THRESHOLD = 0.7

# Latency percentiles published by the daily report.
LATENCY_PERCENTILES = (50, 95, 99)

# near_miss is the leading indicator; failed_tasks no longer triggers it.
INVESTIGATION_TRIGGER = "near_miss"


def _step_table(value: float, table: Sequence[tuple], floor: float) -> float:
    retained = floor
    for threshold, points in table:
        if value >= threshold:
            retained = points
    return retained


def score_completeness(expected: Sequence[str], produced: Sequence[str]) -> float:
    """Fraction of expected outputs that are present and non-empty (0..1)."""
    if not expected:
        return 1.0
    have = {str(p).strip() for p in produced if str(p).strip()}
    hits = sum(1 for e in expected if str(e).strip() in have)
    return hits / len(expected)


def score_rework(retries: int) -> float:
    """1.0 when the task succeeded first try, decaying with retries."""
    retries = max(0, int(retries))
    if retries in REWORK_TABLE:
        return REWORK_TABLE[retries]
    return max(REWORK_FLOOR, REWORK_TABLE[3] * (0.5 ** (retries - 3)))


def score_human_correction(edit_ratio: float, rewritten: bool = False) -> float:
    """1.0 when nobody touched the output, decaying with how much was changed."""
    if rewritten:
        return EDIT_FLOOR
    return _step_table(max(0.0, min(1.0, edit_ratio)), EDIT_TABLE, EDIT_FLOOR)


@dataclass
class QualityBreakdown:
    completeness: float
    rework: float
    human_correction: float
    quality_score: int
    soft_failure: bool
    reasons: List[str] = field(default_factory=list)


@dataclass
class TaskMetrics:
    """Per-task quality + latency record written to the daily log."""
    task_id: str
    input_signature: str
    success: bool
    quality_score: float          # 0..1
    latency_ms: int
    retry_count: int              # internal retries, not surfaced as failure
    tool_call_count: int
    near_miss: bool
    day: str = field(default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    reasons: List[str] = field(default_factory=list)

    @property
    def is_near_miss(self) -> bool:
        return self.near_miss


def score_task(
    expected_outputs: Sequence[str] = (),
    produced_outputs: Sequence[str] = (),
    retries: int = 0,
    edit_ratio: float = 0.0,
    rewritten: bool = False,
) -> QualityBreakdown:
    """Score one task 0-100 and flag it as a soft failure."""
    c = score_completeness(expected_outputs, produced_outputs)
    r = score_rework(retries)
    h = score_human_correction(edit_ratio, rewritten)

    total = int(round(
        WEIGHTS["completeness"] * c
        + WEIGHTS["rework"] * r
        + WEIGHTS["human_correction"] * h
    ))
    total = max(0, min(100, total))

    reasons: List[str] = []
    if c < 1.0:
        missing = [e for e in expected_outputs if str(e).strip() not in
                   {str(p).strip() for p in produced_outputs}]
        reasons.append("missing_outputs:" + ",".join(missing[:5]))
    if retries > 0:
        reasons.append(f"retries:{retries}")
    if rewritten:
        reasons.append("human_rewrote")
    elif edit_ratio > 0:
        reasons.append(f"human_edited:{edit_ratio:.2f}")

    # Soft failure: reported as success but clearly not clean.
    soft_failure = total < 70 or retries > 0 or rewritten or c < 1.0

    return QualityBreakdown(
        completeness=round(c, 4),
        rework=round(r, 4),
        human_correction=round(h, 4),
        quality_score=total,
        soft_failure=soft_failure,
        reasons=reasons,
    )


def is_near_miss(quality_score: float, retry_count: int) -> bool:
    """Leading indicator: invisible retries or a low-confidence result."""
    return int(retry_count) > 0 or float(quality_score) < NEAR_MISS_QUALITY_THRESHOLD


def build_task_metrics(
    task_id: str,
    input_signature: str,
    success: bool,
    quality_score: float,
    latency_ms: int,
    retry_count: int = 0,
    tool_call_count: int = 0,
    reasons: Optional[Sequence[str]] = None,
) -> TaskMetrics:
    """Assemble the per-task quality + latency record."""
    q = max(0.0, min(1.0, float(quality_score)))
    return TaskMetrics(
        task_id=task_id,
        input_signature=input_signature,
        success=bool(success),
        quality_score=round(q, 4),
        latency_ms=max(0, int(latency_ms)),
        retry_count=max(0, int(retry_count)),
        tool_call_count=max(0, int(tool_call_count)),