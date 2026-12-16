"""Soft-failure detection for task runs.

The existing success metric is binary: a task either succeeded (100%) or it did
not. That hides a large middle ground -- tasks that "succeeded" but were slow,
needed retries, emitted validation warnings, returned truncated payloads, hit a
tool timeout, overflowed the context window, were schema-repaired, or were
corrected by a human.

This module scores every task 0-100 on those ignored signals, maintains a
`soft_failures` counter, appends every scored run to
`metrics/soft_failures.jsonl`, and produces a daily digest of the ten
lowest-scoring tasks. The digest is wired into the existing reporting path so
that it renders *above* the success-rate line.

`SoftFailureDetector.detect()` returns the ranked (worst-first) list of scores.
A threshold rule promotes any signature whose average score exceeds 40 across 5
or more runs to a `watchlist` entry in `metrics/watchlist.json`.

Scoring (penalties subtracted from a clean 100):

    duration > p95 of the task's signature       30 pts
    retry count > 0                              25 pts
    human override / correction                  25 pts
    context-window overflow                      20 pts
    output validation warnings                   20 pts  (scaled by count)
    truncated or empty response                  15 pts
    tool timeout                                 15 pts
    unexpected schema drift / repair             10 pts
"""

from __future__ import annotations

import json
import threading
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Signal weights
# --------------------------------------------------------------------------

LATENCY_PENALTY = 30
LATENCY_RATIO_THRESHOLD = 2.0

RETRY_PENALTY = 25

HUMAN_OVERRIDE_PENALTY = 25

CONTEXT_OVERFLOW_PENALTY = 20

VALIDATION_PENALTY = 20
VALIDATION_WARNING_CAP = 3  # 3+ warnings saturates the penalty

TRUNCATION_PENALTY = 15

TOOL_TIMEOUT_PENALTY = 15

SCHEMA_DRIFT_PENALTY = 10

CLEAN_SCORE = 100

# Baseline p95 latency, in milliseconds, per task type. Used when a signature
# has not accumulated enough of its own history to derive a p95.
TASK_TYPE_BASELINE_P95_MS: Dict[str, float] = {
    "extract": 900.0,
    "transform": 1400.0,
    "load": 700.0,
    "validate": 400.0,
    "embed": 2500.0,
    "summarize": 3200.0,
}
DEFAULT_BASELINE_P95_MS = 1500.0

# Signature history needed before its own p95 is trusted over the table above.
SIGNATURE_P95_MIN_SAMPLES = 5

DIGEST_SIZE = 10

# Watchlist promotion rule.
WATCHLIST_SCORE_THRESHOLD = 40.0
WATCHLIST_MIN_RUNS = 5

METRICS_DIR = Path("metrics")
SOFT_FAILURES_FILENAME = "soft_failures.jsonl"
WATCHLIST_FILENAME = "watchlist.json"

# `Tuple_str` is a tiny alias kept for readability in the dataclasses below.
Tuple_str = tuple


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
    human_override_penalty: int = 0
    human_override: bool = False
    context_overflow_penalty: int = 0
    context_overflow: bool = False
    validation_penalty: int = 0
    validation_warnings: int = 0
    truncation_penalty: int = 0
    tool_timeout_penalty: int = 0
    tool_timeout: bool =