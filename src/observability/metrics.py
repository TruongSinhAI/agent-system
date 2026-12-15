"""Per-task metrics collection, latency percentiles, cost accounting and the
``dashboard`` CLI widget.

Replaces the legacy binary success counter with a :class:`MetricsCollector` that
records, for every task: ``task_signature``, ``duration_ms``, ``token_in``,
``token_out``, ``retry_count``, ``repair_count``, ``tool_calls``,
``tool_errors``, ``tool_calls_by_name``, ``tool_errors_by_name``, ``rule_hit``
and ``cache_hit``.  Every metric is aggregated *per dimension*
(``task_signature``) so that latency, cost, reliability and volume can be
compared across task kinds instead of only in aggregate.

Public surface
--------------
* ``MetricsCollector``  - thread-safe accumulator / query API.
* ``collector``         - process-wide singleton used by the runtime.
* ``MetricsStore``      - rolling 30-day SQLite table ``metrics_daily``.
* ``dashboard_widget``  - six-panel dict for the UI widget:
    1. p50/p95 duration per ``task_signature``
    2. token cost per task signature and per day
    3. retry / repair count per task signature
    4. tool error rate by tool name
    5. rule-hit rate (% of tasks served from ``knowledge/rules.yaml``)
    6. task complexity histogram by tool-call count
* ``python -m cli.metrics dashboard`` - prints the same six panels as a rich
  table and appends a JSON line to ``metrics/history.jsonl`` for trend charts.
* ``python -m cli.metrics report --days 30`` - legacy alias of ``dashboard``.

Trends survive restarts because every recorded task is folded into the
``metrics_daily`` SQLite table, which is pruned to a rolling 30-day window, and
because each run appends a daily rollup line to ``metrics/history.jsonl`` so
that day-over-day movement is visible rather than only "today".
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
    "repair": 0.0002,
}

LATENCY_QUANTILES = (50, 95, 99)

#: Sentinel dimension used when a record does not declare a task signature.
UNKNOWN_TASK_TYPE = "unknown"

#: Complexity buckets, keyed by tool-call count ("5+" is the open tail).
COMPLEXITY_BUCKETS: Tuple[str, ...] = ("0", "1",