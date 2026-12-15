"""Dimensional telemetry for agent task execution.

This module adds the metrics layer that did not previously exist.  Every
task execution is recorded along five dimensions:

    task_type          e.g. "code_edit", "research", "summarize"
    tool_used          e.g. "shell", "http", "fs"
    model_variant      e.g. "acme-large-2403", "acme-mini-2403"
    input_size_bucket  coarse bucket of prompt size (see INPUT_SIZE_EDGES)
    time_of_day        UTC hour-of-day bucket (0..23)

For each dimension tuple we emit p50 / p95 / p99 latency, token cost,
retry count and human-intervention rate.  Raw events plus the rolled-up
segment windows are persisted to a rolling 30-day DuckDB database
(``metrics.duckdb``; override with ``METRICS_DB`` or --db).  A SQLite
fallback (``metrics.db``) is used automatically when duckdb is absent.

CLI
---
    python -m telemetry report slowest --by task_type
    python -m telemetry report cost    --by model_variant
    python -m telemetry digest                 # daily 25% regression digest
    python -m telemetry prune                  # enforce 30-day retention
    python -m telemetry record --task-type code_edit ...   # manual event
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import os
import sqlite3
import statistics
import sys
import time
from typing import Any, Iterable, Iterator, Sequence

__all__ = [
    "DIMENSIONS",
    "INPUT_SIZE_EDGES",
    "RETENTION_DAYS",
    "REGRESSION_THRESHOLD",
    "MetricsStore",
    "TaskEvent",
    "input_size_bucket",
    "time_of_day_bucket",
    "record_task",
    "observe",
    "main",
]

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

DEFAULT_DB_PATH = os.environ.get("METRICS_DB", "metrics.duckdb")
RETENTION_DAYS = 30
BASELINE_DAYS = 7
CURRENT_WINDOW_HOURS = 24
REGRESSION_THRESHOLD = 0.25  # flag >25% increase vs 7-day