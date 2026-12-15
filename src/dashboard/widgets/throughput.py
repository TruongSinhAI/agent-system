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
"""

from __future__ import annotations

import argparse
import json
import math
import re
from dataclasses import dataclass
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
    (6, 