# src/dashboard/metrics.py
"""Aggregated telemetry metrics backing the System Health dashboard widget.

All aggregates are derived from the append-only task telemetry log at
``data/telemetry/tasks.jsonl`` (one JSON object per line).

Public entry point::

    from src.dashboard.metrics import get_metrics

    metrics = get_metrics(range="14d")

The returned mapping contains the four panels rendered by the widget:

``success_rate``
    Saturated success-rate gauge (``value`` in ``[0, 1]`` plus a ``0..5``
    saturation level and a rendered arc).
``throughput``
    Sparkline of tasks/hour over the trailing 14 days.
``complexity``
    Histogram of tasks bucketed by tool-call count and by duration.
``latency``
    p50/p95 duration per task type.
``knowledge_coverage``
    Percentage of *today's* tasks that retrieved at least one KB entry.

...plus the ``system dashboard`` widget trio added for the health board:

``task_volume``
    Hourly task-volume sparkline covering the trailing 7 days
    (``SPARKLINE_DAYS * HOURS_PER_DAY`` buckets, oldest first).
``cost_latency``
    p50/p95 duration *and* p50/p95 token cost, grouped by ``task_type``.
``knowledge_coverage_gauge``
    Gauge (``value`` in ``[0, 1]``) of today's tasks that matched an
    existing knowledge-base entry.

...and the ``TaskThroughputWidget`` quartet rendered by the operations
dashboard:

``throughput_sparkline``
    Hourly task-count sparkline for the trailing 24 hours with a p50/p95
    duration overlay per bucket.
``success_rate_trend``
    Daily success rate over the trailing 30 days; when the
    SilentFailureDetector is in the ``WARN`` state the trend carries a
    banner line.
``kb_coverage``
    Bar of tasks-with-matching-KB-entry over total tasks, plus the top
    ``UNCOVERED_TOP_N`` uncovered signatures.
``cost_trend``
    Cost-per-task and token-per-task trend over the trailing 30 days.

The same mapping is emitted verbatim by the scrape endpoint::

    system metrics --json

which prints the JSON document (no prose, no banner) so it can be piped
into any scraper.  The operations-dashboard quartet is exposed by the
``status`` sub-command::

    system status --telemetry --json

"""

from __future__ import annotations

import argparse
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "get_metrics",
    "load_records",
    "iter_records",
    "percentile",
    "MetricsError",
    "DEFAULT_TELEMETRY_PATH",
    "DEFAULT_RANGE",
    "DASHBOARD_WIDGETS",
    "TaskThroughputWidget",
    "Panel",
    "build_parser",
    "main",
]


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TELEMETRY_PATH = REPO_ROOT / "data" / "telemetry" / "tasks.jsonl"

DEFAULT_RANGE = "14d"

#: Window of the throughput sparkline, in days (fixed at 14 per spec).
THROUGHPUT_DAYS = 14
HOURS_PER_DAY = 24

#: Tool-call histogram buckets, upper bound inclusive (``None`` = unbounded).
TOOL_CALL_BUCKETS: Tuple[Tuple[int, Optional[int]], ...] = (
    (0, 0),
    (1, 2),
    (3, 5),
    (6, 10),
    (11, 20),
    (21, None),
)

#: Duration histogram buckets, in seconds (upper bound inclusive).
DURATION_BUCKETS: Tuple[Tuple[float, Optional[float]], ...] = (
    (0.0, 5.0),
    (5.0, 30.0),
    (30.0, 120.0),
    (120.0, 600.0),
    (600.0, None),
)

#: Window of the task-volume sparkline, in days (fixed at 7 per spec).
SPARKLINE_DAYS = 7
SPARKLINE_BUCKETS = SPARKLINE_DAYS * HOURS_PER_DAY

#: Latency percentiles reported per task type.
LATENCY_PERCENTILES: Tuple[float, float] = (50.0, 95.0)

#: Token-cost fields summed per record, in precedence order.
TOKEN_COST_FIELDS: Tuple[str, ...] = ("input_tokens", "output_tokens", "tokens", "token_cost")

#: Keys under which a record may carry its knowledge-base matches.
KB_MATCH_KEYS: Tuple[str, ...] = ("kb_matches", "kb_entries", "kb_hits", "kb_ids")

#: Saturation steps for the success-rate gauge.
SUCCESS_LEVELS = 6

#: The ``system dashboard`` widget trio keys.
DASHBOARD_WIDGETS: Tuple[str, ...] = (
    "task_volume",
    "cost_latency",
    "knowledge_coverage_gauge",
)

#: The ``TaskThroughputWidget`` panel keys, in render order.
THROUGHPUT_WIDGET_PANELS: Tuple[str, ...] = (
    "throughput_spark