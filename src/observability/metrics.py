"""Per-task metrics collection, latency percentiles, cost accounting and reporting.

Replaces the legacy binary success counter with a :class:`MetricsCollector` that
records, for every task: ``task_type``, ``duration_ms``, ``token_in``,
``token_out``, ``retry_count``, ``tool_calls_made``, ``fallback_used`` and
``cache_hit``.  Every metric is aggregated *per dimension* (``task_type``) so
that latency, cost and volume can be compared across task kinds instead of only
in aggregate.

Public surface
--------------
* ``MetricsCollector``  - thread-safe accumulator / query API.
* ``collector``         - process-wide singleton used by the runtime.
* ``MetricsStore``      - rolling 30-day SQLite table ``metrics_daily``.
* ``dashboard_widget``  - four-panel dict for the UI widget:
    1. p50/p95/p99 latency per ``task_type``
    2. token/cost per ``task_type`` with daily trend
    3. ``task_type`` volume mix
    4. retry / near-miss count (tasks that succeeded only after a retry or a
       fallback)
* ``python -m cli.metrics report --days 30`` - prints the same four panels and
  appends a JSON line to ``metrics/history.jsonl`` for trend charts.
* ``python -m cli.metrics --report daily`` - legacy alias of ``report``.

Trends survive restarts because every recorded task is folded into the
``metrics_daily`` SQLite table, which is pruned to a rolling 30-day window.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "TaskRecord",
    "DimensionAggregate",
    "MetricsCollector",
    "MetricsStore",
    "collector",
    "reset_collector",
    "dashboard_widget",
    "daily_report",
    "render_table",
    "append_history",
    "prune_history",
    "main",
]

# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #

HISTORY_PATH = Path(os.environ.get("METRICS_HISTORY_PATH", "metrics/history.jsonl"))

#: Rolling window for the ``metrics_daily`` SQLite table.
RETENTION_DAYS = int(os.environ.get("METRICS_RETENTION_DAYS", "30"))

DB_PATH = Path(os.environ.get("METRICS_DB_PATH", "metrics/metrics.sqlite3"))

#: USD per 1k tokens / per tool call / per retry.  Override via env or pricing().
DEFAULT_PRICING: Dict[str, float] = {
    "input_per_1k": 0.003,
    "output_per_1k": 0.015,
    "tool_call": 0.0004,
    "retry": 0.0002,
}

LATENCY_QUANTILES = (50, 95, 99)

#: Sentinel dimension used when a record does not declare a task type.
UNKNOWN_TASK_TYPE = "unknown"


def pricing() -> Dict[str, float]:
    """Return the active price book, honouring ``METRICS_PRICING`` overrides."""
    book = dict(DEFAULT_PRICING)
    raw = os.environ.get("METRICS_PRICING")
    if raw:
        try:
            book.update({k: float(v) for k, v in json.loads(raw).items()})
        except (ValueError, TypeError):
            pass
    return book


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def day_key(ts: Optional[str] = None) -> str:
    """UTC ``YYYY-MM-DD`` key used by the ``metrics_daily`` table."""
    if ts:
        try:
            return datetime.fromisoformat(ts).astimezone(timezone.utc).date().isoformat()
        except ValueError:
            pass
    return datetime.now(timezone.utc).date().isoformat()


# --------------------------------------------------------------------------- #
# records
# --------------------------------------------------------------------------- #


@dataclass
class TaskRecord:
    """One completed task, exactly the fields the collector is required to keep."""

    task_id: str
    duration_ms: float
    task_type: str = UNKNOWN_TASK_TYPE
    token_in: int = 0
    token_out: int = 0
    retry_count: int = 0
    tool_calls