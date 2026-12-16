"""Task outcome classification, quality scoring, and ledger persistence.

Replaces the previous binary pass/fail signal. The old detector reported a
100.0% success rate with 0 failures over 7 days, which is a degenerate
signal: it only catches hard exceptions and misses semantic failures.

This module classifies every task into one of three tiers:

    success   - explicit acceptance criteria met
    degraded  - task completed but with retries, fallbacks, empty results,
                or partial output
    failure   - task did not complete, or acceptance criteria not met

All three tiers are persisted to the task ledger together with a
``quality_score`` in [0, 1] derived from retry count, output length sanity
checks, and self-verification assertions.

``degraded`` and ``low_quality_score`` events are emitted to the same stream
currently used for failures.

On top of that tiering, ``evaluate(task, result)`` runs an explicit set of
post-condition assertions (artifacts present and non-empty, nothing
swallowed, schema/validity per task type, latency and token cost inside the
p95 baseline) and returns a three-tier outcome of ``success`` /
``near_miss`` / ``failure``. Every ``near_miss`` is appended to
``data/telemetry/outcomes.jsonl`` with machine-readable reason codes
(``retried``, ``empty_output``, ``schema_mismatch``, ``slow``,
``truncated``), and a daily ``detection_confidence`` metric is emitted as the
fraction of tasks for which at least one post-condition check actually ran.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence


# ---------------------------------------------------------------------------
# Outcome tiers
# ---------------------------------------------------------------------------

class Outcome(str, Enum):
    SUCCESS = "success"
    DEGRADED = "degraded"
    NEAR_MISS = "near_miss"
    FAILURE = "failure"


SUCCESS = Outcome.SUCCESS
DEGRADED = Outcome.DEGRADED
NEAR_MISS = Outcome.NEAR_MISS
FAILURE = Outcome.FAILURE


# ---------------------------------------------------------------------------
# Near-miss reason codes
# ---------------------------------------------------------------------------

class ReasonCode(str, Enum):
    RETRIED = "retried"
    EMPTY_OUTPUT = "empty_output"
    SCHEMA_MISMATCH = "schema_mismatch"
    SLOW = "slow"
    TRUNCATED = "truncated"
    SWALLOWED = "swallowed"
    CRITERIA_UNMET = "criteria_unmet"


REASON_CODES = frozenset(rc.value for rc in ReasonCode)


# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class QualityThresholds:
    """Tunable knobs for the quality score and degraded classification."""

    # Retry penalty: each retry beyond the first costs this much quality.
    retry_penalty: float = 0.15
    # Quality floor below which a low_quality_score event is emitted.
    low_quality_floor: float = 0.60
    # Output length sanity: expected minimum, in characters, for non-empty
    # textual output. Below this the output is treated as suspect.
    min_output_chars: int = 24
    # Output length sanity: ratio of actual to expected length below which
    # output is considered truncated / partial.
    min_length_ratio: float = 0.5
    # Weight of each quality component; they are normalised to sum to 1.
    weight_retries: float = 0.35
    weight_length: float = 0.30
    weight_self_verification: float = 0.35

    def normalised(self) -> "QualityThresholds":
        total = (
            self.weight_retries
            + self.weight_length
            + self.weight_self_verification
        )
        if total <= 0:
            raise ValueError("quality weights must sum to a positive value")