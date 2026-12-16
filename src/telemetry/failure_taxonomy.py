"""Structured failure logging for the agent runtime.

Replaces the previous untyped failure log with a structured failure record.

Every exception raised inside the runtime is routed through
``classify_failure()``, which pattern-matches on the exception type and its
message to assign a ``FailureClass`` (defaulting to ``UNKNOWN``).  The
resulting ``FailureRecord`` is appended to ``logs/failures.jsonl`` as one
JSON object per line.

The ``RECENT FAILURES`` report groups records by ``failure_class``, prints the
count per class plus the top 3 ``error_hash`` values for that class, and raises
an alert when ``UNKNOWN`` accounts for more than 20% of all failures.

Because hard failures are rare, the runtime also tracks *near misses*: runs
that succeeded but came close to failing.  ``detect_signals()`` flags four
weak signals -- retries, duration above 2x the p95 for the task type, tool
errors that eventually recovered, and output validation scores below the
threshold.  Near misses are appended to ``knowledge/near_misses.jsonl`` and
surfaced by ``analyze near-misses --window 7d --min-count 3``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import traceback
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

LOG_DIR = Path(os.environ.get("FAILURE_LOG_DIR", "logs"))
FAILURE_LOG = LOG_DIR / "failures.jsonl"
UNKNOWN_RATE_ALERT_THRESHOLD = 0.20
TOP_N_HASHES_PER_CLASS = 3

NEAR_MISS_DIR = Path(os.environ.get("NEAR_MISS_DIR", "knowledge"))
NEAR_MISS_LOG = NEAR_MISS_DIR / "near_misses.jsonl"
DURATION_P95_MULTIPLIER = 2.0
VALIDATION_SCORE_THRESHOLD = float(os.environ.get("NEAR_MISS_VALIDATION_THRESHOLD", "0.8"))
NEAR_MISS_DEFAULT_WINDOW = "7d"
NEAR_MISS_DEFAULT_MIN_COUNT = 3
NEAR_MISS_TOP_SIGNALS = 5

# Signals that count as a near miss, in reporting order.
NEAR_MISS_SIGNALS = (
    "retry",
    "slow",
    "tool_error_recovered",
    "low_validation_score",
)


class FailureClass(str, Enum):
    """Coarse classification of a runtime failure."""

    TIMEOUT = "TIMEOUT"
    TOOL_ERROR = "TOOL_ERROR"
    VALIDATION = "VALIDATION"
    RATE_LIMIT = "RATE_LIMIT"
    AUTH = "AUTH"
    PROMPT_AMBIGUITY = "PROMPT_AMBIGUITY"
    DEPENDENCY_MISSING = "DEPENDENCY_MISSING"
    UNKNOWN = "UNKNOWN"


@dataclass
class FailureRecord:
    """A single structured failure event."""

    timestamp: str
    task_id: str
    task_type: str
    failure_class: FailureClass
    tool_name: str
    error_hash: str
    retry_count: int
    recovered: bool = False

    def to_json(self) -> str:
        payload = asdict(self)
        payload["failure_class"] = self.failure_class.value
        return json.dumps(payload, sort_keys=True)


@dataclass
class NearMissRecord:
    """A run that succeeded but tripped one or more weak signals."""

    timestamp: str
    task_id: str
    task_type: str
    tool_name: str
    duration_ms: int
    p95_duration_ms: int
    retry_count: int
    tool_error_count: int
    succeeded: bool
    validation_score: float
    signals: list[str] = field(default_factory=list