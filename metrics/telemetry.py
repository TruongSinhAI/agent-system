"""Task telemetry: per-task metrics, windowed aggregation, and daily rollup persistence.

Extends the previous binary success/fail telemetry with per-task:

    duration_ms, tokens_in, tokens_out, tool_calls, retries,
    human_interventions, steps_used, quality_score (0-1)

`summarize(window='7d') -> Report` computes p50/p95 latency, cost per task,
cost per successful task, retry rate, and success rate bucketed by `task_type`
and by task complexity tier.  Results are persisted to a daily rollup table in
`metrics/history.db` so trends are queryable without recomputing from raw logs.

Only the standard library is used.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import threading
import time
from bisect import bisect_right
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "TaskTelemetry",
    "ComplexityTier",
    "classify_complexity",
    "quality_score_from_results",
    "CostModel",
    "TelemetryRecorder",
    "Histogram",
    "BucketStats",
    "LatencyStats",
    "CostStats",
    "DayReport",
    "Report",
    "RollupStore",
    "summarize",
    "TrendPoint",
    "TrendLine",
    "Dashboard",
    "render_dashboard",
]

DEFAULT_DB_PATH = os.environ.get("METRICS_DB_PATH", os.path.join("metrics", "history.db"))
DEFAULT_JSONL_PATH = os.environ.get("METRICS_JSONL_PATH", os.path.join("metrics", "daily.jsonl"))

# --------------------------------------------------------------------------- #
# Complexity tiers
# --------------------------------------------------------------------------- #


class ComplexityTier(str, Enum):
    """Coarse buckets used to slice success rate / latency."""

    TRIVIAL = "trivial"
    SIMPLE = "simple"
    MODERATE = "moderate"
    COMPLEX = "complex"
    UNKNOWN = "unknown"


#: Thresholds: (max tool calls, max steps, required keywords) -> tier