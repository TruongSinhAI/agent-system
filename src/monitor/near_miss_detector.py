```python
"""Soft-failure ("near-miss") detection for the sysdiag telemetry pipeline.

The success counter only answers "did this task return a result?".  It is
blind to the work that happened *around* that result: retries, swallowed tool
errors, latency outliers, degenerate output, and the user quietly re-asking
the same question because the first answer was useless.

This module scores every task against a small set of *soft-failure signals*,
tags any task that trips ``min_signals`` (default 2) of them as ``near_miss``,
and appends the record to ``metrics/near_misses.jsonl``.

Signals
-------
``retries``          task was retried at least ``retry_threshold`` times
``tool_errors``      >= ``tool_error_threshold`` non-fatal tool errors
``slow_vs_p90``      duration exceeds the p90 baseline for its task class
``empty_output``     output was empty / whitespace only
``short_output``     output was non-empty but under ``short_output_chars``
``duplicate_task``   the user re-issued a near-duplicate task within 15 min

Public API
----------
    evaluate_task(task, baselines, corpus) -> NearMissRecord | None
    scan(tasks, ...)                      -> list[NearMissRecord]
    record_near_misses(records, path)     -> int
    build_weekly_digest(...)              -> dict
    add_near_misses_parser(subparsers)    -> CLI wiring for `sysdiag near-misses`
    register_jobs(scheduler)              -> weekly digest job
"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import json
import math
import os
import re
import statistics
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

SCHEMA_VERSION = 1

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

METRICS_DIR = Path(os.environ.get("SYSDIAG_METRICS_DIR", "metrics"))
NEAR_MISS_LOG = METRICS_DIR / "near_misses.jsonl"
DIGEST_DIR = METRICS_DIR / "digests"

DEFAULT_MIN_SIGNALS = 2
RETRY_THRESHOLD = 1
TOOL_ERROR_THRESHOLD = 1
SHORT_OUTPUT_CHARS = 40
NEAR_DUPLICATE_WINDOW = timedelta(minutes=15)
NEAR_DUPLICATE_SIMILARITY = 0.85
NEAR_DUPLICATE_TOKEN_JACCARD = 0.75
DEFAULT_P90_WINDOW = timedelta(days=14)
MIN_BASELINE_SAMPLES = 5
GLOBAL_TASK_CLASS = "__global__"

SIGNALS: tuple[str, ...] = (
    "retries",
    "tool_errors",
    "slow_vs_p90",
    "empty_output",
    "short_output",
    "duplicate_task",
)

SIGNAL_LABELS: Mapping[str, str] = {
    "retries": "task retried",
    "tool_errors": "non-fatal tool errors",
    "slow_vs_p90": "duration over p90 baseline",
    "empty_output": "empty output",
    "short_output": "short output",
    "duplicate_task": "near-duplicate re-issue within 15 min",
}


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_timestamp(value: Any) -> datetime | None:
    """Best-effort ISO-8601 parse that always returns an aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
                with contextlib.suppress(ValueError):
                    dt = datetime.strptime(text, fmt)
                    break
            else:
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_window(spec: Any) -> timedelta:
    """Parse ``30m`` / ``12h`` / ``7d`` / ``2w`` / ``3600s`` into a timedelta."""
    if isinstance(spec, timedelta):
       