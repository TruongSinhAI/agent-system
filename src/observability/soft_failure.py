"""Soft-failure detection for task runs.

The existing success metric is binary: a task either succeeded (100%) or it did
not. That hides a large middle ground -- tasks that "succeeded" but were slow,
needed retries, emitted validation warnings, returned truncated payloads, or
drifted from the expected output schema.

This module scores every task 0-100 on those ignored signals, maintains a
`soft_failures` counter, and produces a daily digest of the ten lowest-scoring
tasks. The digest is wired into the existing reporting path so that it renders
*above* the success-rate line.

Scoring (penalties subtracted from a clean 100):

    p95 latency > 2x task-type baseline        30 pts
    retry count > 0                            25 pts
    output validation warnings                 20 pts  (scaled by count)
    truncated or empty response                15 pts
    unexpected schema drift                    10 pts
"""

from __future__ import annotations

import threading
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------
# Signal weights
# --------------------------------------------------------------------------

LATENCY_PENALTY = 30
LATENCY_RATIO_THRESHOLD = 2.0

RETRY_PENALTY = 25

VALIDATION_PENALTY = 20
VALIDATION_WARNING_CAP = 3  # 3+ warnings saturates the penalty

TRUNCATION_PENALTY = 15

SCHEMA_DRIFT_PENALTY = 10

CLEAN_SCORE = 100

# Baseline p95 latency, in milliseconds, per task type.
TASK_TYPE_BASELINE_P95_MS: Dict[str, float] = {
    "extract": 900.0,
    "transform": 1400.0,
    "load": 700.0,
    "validate": 400.0,
    "embed": 2500.0,
    "summarize": 3200.0,
}
DEFAULT_BASELINE_P95_MS = 1500.0

DIGEST_SIZE = 10


# --------------------------------------------------------------------------
# Score container
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class SignalBreakdown:
    """Per-signal penalty detail for a single task."""

    latency_penalty: int = 0
    latency_ratio: float = 0.0
    retry_penalty: int = 0
    retries: int = 0
    validation_penalty: int = 0
    validation_warnings: int = 0
    truncation_penalty: int = 0
    schema_drift_penalty: int = 0
    notes: Tuple_str = field(default_factory=tuple)


@dataclass(frozen=True)
class SoftFailureScore:
    """Result of scoring one task."""

    task_id: str
    task_type: str
    score: int
    penalties: SignalBreakdown
    soft_failure: bool

    @property
    def triggered(self) -> List[str]:
        out = []
        if self.penalties.latency_penalty:
            out.append(f"latency {self.penalties.latency_ratio:.1f}x baseline")
        if self.penalties.retry_penalty:
            out.append(f"{self.penalties.retries} retr{'y' if self.penalties.retries == 1 else 'ies'}")
        if self.penalties.validation_penalty:
            out.append(f"{self.penalties.validation_warnings} validation warning(s)")
        if self.penalties.truncation_penalty:
            out.append("truncated/empty response")
        if self.penalties.schema_drift_penalty:
            out.append("schema drift")
        return out


# `Tuple_str` is a tiny alias kept for readability in the dataclass above.
Tuple_str = tuple


# --------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------


def baseline_p95_ms(task_type: str) -> float:
    return TASK_TYPE_BASELINE_P95_MS.get(task_type, DEFAULT_BASELINE_P95_MS)


def _is_truncated_or_empty(result: Mapping[str, Any]) -> bool:
    if result.get("truncated"):
        return True
    payload = result.get("output")
    if payload is None:
        return True
    if isinstance(payload, (str, bytes, list, dict)) and len(payload) == 0:
        return True
    return False


def _has_schema_drift(result: Mapping[str, Any]) -> bool:
    if result.get("schema_drift"):
        return True
    drift = result.get("unexpected_fields")
    return bool(drift)


def score_task(task_id: str, task_type: str, result: Mapping[str, Any]) -> SoftFailureScore:
    """Score a single task result 0-100 on the signals the success metric ignores."""
    p95 = float(result.get("p95_latency_ms", 0.0) or 0.0)
    baseline = baseline_p95_ms(task_type)
    ratio = (p95 / baseline) if baseline > 0 else 0.0
    latency_penalty = LATENCY_PENALTY if ratio > LATENCY_RATIO_THRESHOLD else 0

    retries = int(result.get("retry_count", 0) or 0)
    retry_penalty = RETRY_PENALTY if retries > 0 else 0

    warnings = int(result.get("validation_warnings", 0) or 0)
    if warnings <= 0:
        validation_penalty = 0
    else:
        validation_penalty = min(
            VALIDATION_PENALTY,
            round(VALIDATION_PENALTY * min(warnings, VALIDATION_WARNING_CAP) / VALIDATION_WARNING_CAP),
        )

    truncation_penalty = TRUNCATION_PENALTY if _is_truncated_or_empty(result) else 0
    schema_drift_penalty = SCHEMA_DRIFT_PENALTY if _has_schema_drift(result) else 0

    total = (
        latency_penalty
        + retry_penalty
        + validation_penalty
        + truncation_penalty
        + schema_drift_penalty
    )
    score = max(0, CLEAN_SCORE - total)

    penalties = SignalBreakdown(
        latency_penalty=latency_penalty,
        latency_ratio=ratio,
        retry_penalty=retry_penalty,
        retries=retries,
        validation_penalty=validation_penalty,
        validation_warnings=warnings,
        truncation_penalty=truncation_penalty,
        schema_drift_penalty=schema_drift_penalty,
    )

    return SoftFailureScore(
        task_id=task_id,
        task_type=task_type,
        score=score,
        penalties=penalties,
        soft_failure=total > 0,
    )


# --------------------------------------------------------------------------
# Counter
# --------------------------------------------------------------------------


class SoftFailureCounter:
    """Thread-safe `soft_failures` counter plus per-day score retention."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
       