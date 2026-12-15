```python
"""Golden-trace regression harness for ``agentctl eval``.

Two subcommands are provided:

``agentctl eval snapshot --from 2024-01-01 --limit 50``
    Select representative *completed* task traces (stratified by ``task_type``)
    and persist their inputs plus the expected verification checks to
    ``tests/golden/traces.jsonl``.  The pass-rate observed at snapshot time is
    written to ``tests/golden/baseline.json`` and later used as the regression
    baseline.

``agentctl eval replay``
    Re-execute every stored trace against the *current* prompt / model / tool
    configuration and report the pass rate, latency delta and token-cost delta
    per ``task_type``.  The process exits non-zero when the overall pass rate
    drops more than 2% below the stored baseline.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

__all__ = [
    "PASS_RATE_TOLERANCE",
    "TraceRecord",
    "ReplayOutcome",
    "TaskTypeReport",
    "ReplayReport",
    "stratified_sample",
    "build_snapshot",
    "cmd_snapshot",
    "cmd_replay",
    "build_parser",
    "main",
]

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

#: Maximum tolerated pass-rate regression before the harness fails the build.
PASS_RATE_TOLERANCE = 0.02

GOLDEN_DIR = Path("tests/golden")
TRACES_PATH = GOLDEN_DIR / "traces.jsonl"
BASELINE_PATH = GOLDEN_DIR / "baseline.json"
LAST_RUN_PATH = GOLDEN_DIR / "last_replay.json"

EXIT_OK = 0
EXIT_REGRESSION = 1
EXIT_ERROR = 2

# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_timestamp(value: Any) -> datetime:
    """Parse an ISO-8601 / date string into an aware ``datetime``."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        raise ValueError("empty timestamp")
    if text.endswith("