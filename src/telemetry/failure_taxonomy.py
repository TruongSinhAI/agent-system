"""Structured failure logging and near-miss detection for the agent runtime.

Replaces the previous untyped failure log with a structured failure record
built on a fixed failure taxonomy.

Every non-success path inside the runtime is routed through
``classify_failure()``, which pattern-matches on the exception type and its
message and assigns exactly one ``FailureClass`` from
{tool_error, timeout, validation, auth, rate_limit, dependency, parser,
unknown}.  Classification is mandatory: a record that cannot be classified
still lands in the log as ``UNKNOWN`` rather than being dropped.  Every record
carries the full diagnostic envelope -- ``failed_step_index``, ``tool_name``,
``args_redacted``, ``trace_id``, ``retryable`` and ``backoff_ms`` -- and is
appended as one JSON object per line to ``failures/failures.jsonl``.

``failures summarize --by taxonomy --by tool`` aggregates the append log by
any combination of those dimensions, prints counts plus the retryable split
and the top ``error_hash`` values per bucket, and raises an alert when
``UNKNOWN`` accounts for more than 20% of all failures.

The ``retry`` wrapper is append-only with respect to attempts: each attempt
increments ``retry_count`` and appends its own record, so earlier attempts are
never overwritten.  The final classification is attached to the record for the
last attempt (and to the terminal record when the wrapper gives up), which is
the one the summariser treats as authoritative for a task.

Because hard failures are rare, the runtime also tracks *near misses*: runs
that succeeded but came close to failing.  ``detect_signals()`` flags four
weak signals -- retries, duration above 2x the p95 for the task type, tool
errors that eventually recovered, and output validation scores below the
threshold.  Near misses are appended to ``knowledge/near_misses.jsonl`` and
surfaced by ``failures near-misses --window 7d --min-count 3``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
import traceback
import uuid
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional

FAILURE_DIR = Path(os.environ.get("FAILURE_LOG_DIR", "failures"))
FAILURE_LOG = FAILURE_DIR / "failures.jsonl"
UNKNOWN_RATE_ALERT_THRESHOLD = 0.20
TOP_N_HASHES_PER_BUCKET = 3

NEAR_MISS_DIR = Path(os.environ.get("NEAR_MISS_DIR", "knowledge"))
NEAR_MISS_LOG = NEAR_MISS_DIR / "near_misses.jsonl"
DURATION_P95_MULTIPLIER = 2.0
VALIDATION_SCORE_THRESHOLD = float(os.environ.get("NEAR_MISS_VALIDATION_THRESHOLD", "0.8"))
NEAR_MISS_DEFAULT_WINDOW = "7d"
NEAR_MISS_DEFAULT_MIN_COUNT = 3
NEAR_MISS_TOP_SIGNALS = 5

DEFAULT_MAX_ATTEMPTS = 4
DEFAULT_BACKOFF_MS = 250
BACKOFF_CAP_MS = 30_000

# Keys whose values are masked before arguments are persisted.
REDACTED_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "authorization",
        "cookie",
        "password",
        "secret",
        "session",
        "token",
    }
)
REDACTED_PLACEHOLDER = "<redacted>"
ARGS_TRUNCATE_AT = 400

# Signals that count as a near miss, in reporting order.
NEAR_MISS_SIGNALS = (
    "retry",
    "slow",
    "tool_error_recovered",
    "low_validation_score",
)


class FailureClass(str, Enum):
    """The failure taxonomy.  Every non-success path maps to exactly one member."""

    TOOL_ERROR = "tool_error"
    TIMEOUT = "timeout"
    VALIDATION = "validation"
    AUTH = "auth"
    RATE_LIMIT = "rate_limit"
    DEPENDENCY = "dependency"
    PARSER = "parser"
    UNKNOWN = "unknown"

    @classmethod
    def coerce(cls, value: Any) -> "FailureClass":
        """Coerce a raw string/enum into a taxonomy member, defaulting to UNKNOWN."""
        if isinstance(value, cls):
            return value
        if value is None:
            return cls.UNKNOWN
        text = str(value).strip().lower()
        for member in cls:
            if member.value == text:
                return member
        return cls.UNKNOWN


# Classes for which a later attempt has a reasonable chance of succeeding.
RETRYABLE_CLASSES = frozenset(
    {
        FailureClass.TOOL_ERROR,
        FailureClass.TIMEOUT,
        FailureClass.RATE_LIMIT,
    }
)

# Ordered pattern table used by ``classify_failure``.  First match wins.
_CLASS_PATTERNS: tuple[tuple[FailureClass, tuple[str, ...]], ...] = (
    (FailureClass.TIMEOUT, ("timed out", "timeout", "deadline exceeded", "read timeout")),
    (FailureClass.RATE_LIMIT, ("rate limit", "429", "too many requests", "throttl")),
    (FailureClass.AUTH, ("unauthorized", "forbidden", "401", "403", "credential", "permission denied