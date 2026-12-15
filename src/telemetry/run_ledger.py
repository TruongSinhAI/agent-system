"""Per-task run ledger.

Appends one structured JSON record to a daily-rotated `data/runs-YYYY-MM-DD.jsonl`
ledger on every task completion (success *or* failure) and mirrors every record
into a SQLite index at `.state/run_ledger.db` so that reporting queries never
have to re-scan the JSONL files.

Each record captures per-task latency, retry count, token cost and per-step
timings:

    record(run)                       -> dict   append one normalized run record
    query(filters)                    -> list   filter existing records
    latency_by_task_type(filters)     -> dict   count, p50/p95/p99 latency
    cost_by_task_type(filters)        -> dict   cost per task type
    aggregate(by, filters)            -> dict   both of the above, merged

CLI:

    ledger stats --since 7d --group-by task_type

prints a table of count, success rate, p95 latency and avg cost per group.

The ledger is wired into the task executor's `finally` block so that both the
success and the failure paths are captured exactly once per task.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

RUNS_PATH = Path(os.environ.get("RUNS_PATH", "data/runs.jsonl"))
DB_PATH = Path(os.environ.get("RUN_LEDGER_DB", ".state/run_ledger.db"))

# Backwards-compatible alias for callers that still import LEDGER_PATH.
LEDGER_PATH = RUNS_PATH

# USD per 1K tokens, overridable for local/pricing experiments.
PRICE_IN_PER_1K = float(os.environ.get("LEDGER_PRICE_IN_PER_1K", "0.003"))
PRICE_OUT_PER_1K = float(os.environ.get("LEDGER_PRICE_OUT_PER_1K", "0.015"))
PRICE_PER_TOOL_CALL = float(os.environ.get("LEDGER_PRICE_PER_TOOL_CALL", "0.0002"))

LEDGER_LOCK = threading.Lock()
_DB_LOCK = threading.Lock()

SCHEMA_FIELDS: Sequence[str] = (
    "task_id",
    "ts",
    "day",
    "task_type",
    "agent",
    "tool_calls",
    "tokens_in",
    "tokens_out",
    "cost_usd",
    "latency_ms",
    "steps",
    "retry_count",
    "success",
    "error_class",
)

# Canonical error taxonomy used when a task fails.
ERROR_CLASSES = (
    "tool_error",
    "timeout",
    "validation",
    "rate_limit",
    "auth",
    "model",
    "cancelled",
    "unknown",
)

# Latency percentiles exposed by the aggregations.
PERCENTILES: Sequence[float] = (50.0, 95.0, 99.0)


# --------------------------------------------------------------------------
# Normalization helpers
# --------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _as_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default