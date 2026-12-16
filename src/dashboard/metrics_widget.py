"""Learning Loop dashboard widget + metrics API.

Panels
------
1. ``kb_growth``          -- KB entries/day sparkline (30d) with retrieval
                             hit-rate overlaid on the same axis.
2. ``cost_per_task``      -- tokens and wall-clock per task, split by task
                             type, with a trend so efficiency gains are
                             *measured*, not assumed.
3. ``top_reused_entries`` -- top-5 most reused KB entries.
4. ``top_kb_gaps``        -- top-5 most frequent KB gaps (questions the KB
                             could not answer).
5. ``reuse_ratio``        -- headline metric: tasks that used >=1 KB entry /
                             total tasks. Target: > 40% within 30 days.

Dashboard (CLI + HTTP)
----------------------
``dashboard serve --port 8400`` renders four widgets from the metrics store:

1. Throughput sparkline of tasks/hour (daily buckets, rate-normalised).
2. Task-type distribution bar chart.
3. Playbook adoption rate (tasks that retrieved a playbook vs. cold tasks).
4. Verification pass-rate and confidence trend.

Every render appends a snapshot to ``metrics/history.jsonl`` so trends stay
visible across days, and ``dashboard snapshot --json`` emits the same payload
for cron/CI consumption (exit code 2 when an alert fires, so CI can gate).

The exact same learning-loop payload is served by ``GET /metrics/learning_loop``
so external alerting can poll it without scraping the dashboard.

Metrics digest
--------------
``MetricsDigest`` covers the dimensions the daily report omits: p50/p95
latency per task type, tokens and cost per task, retry count, and a 7-day
trend sparkline for each. It renders a weekly markdown digest to
``reports/weekly_digest_<date>.md`` and appends a *blind spots* section that
names every tracked metric with no data in the window. Pass
``--compare-week`` to add week-over-week deltas.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Literal, Optional, Sequence, Tuple

from fastapi import APIRouter, Query

# --------------------------------------------------------------------------
# Tunables
# --------------------------------------------------------------------------

DEFAULT_WINDOW_DAYS = 30
REUSE_RATIO_TARGET = 0.40
REUSE_RATIO_DEADLINE_DAYS = 30
SPARKLINE_BUCKETS = 30  # one bucket per day
TOP_N_ENTRIES = 5
TOP_N_GAPS = 5

# Dashboard tunables
DEFAULT_PORT = 8400
DEFAULT_HOST = "127.0.0.1"
DEFAULT_DASHBOARD_FMT = "terminal"  # terminal | html
DASHBOARD_WIDTH = 78
TOP_N_RETRIEVED = 10  # panel 3: most-retrieved entries
UNRETRIEVED_WINDOW_DAYS = 30  # panel 4: "never surfaced in the last 30 days"

SUCCESS_RATE_ALERT = 0.55  # panel 1 alert floor
CONCENTRATION_ALERT = 0.60  # panel 2: top category share of all tasks
UNRETRIEVED_ALERT = 0.25  # panel 4: share of entries never surfaced

# Metrics digest tunables
DIGEST_TREND_DAYS = 7
DIGEST_REPORT_DIR = Path(os.environ.get("DIGEST_REPORT_DIR", "reports"))
DIGEST_FILENAME_FMT = "weekly_digest_{date}.md"
COST_PER_1K_TOKENS = float(os.environ.get("DIGEST_COST_PER_1K_TOKENS", "0.002"))
SPARK_RAMP = " .:-=+*#%@"

# --------------------------------------------------------------------------
# Digest helpers
# --------------------------------------------------------------------------


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_ts(value: Any) -> Optional[dt.datetime]:
    if isinstance(value, dt.datetime):
        return value
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(float(value), tz=dt.timezone.utc)
    if isinstance(value, str) and value:
        try:
            return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def percentile(values: Sequence[float], pct: float) -> Optional[float]:
    """Nearest-rank percentile; ``None`` when the sample is empty."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[rank]


def sparkline(values: Sequence[float]) -> str:
    """Bucket-free unicode sparkline over ``values``."""
    if not values:
        return ""
    lo, hi = min(values), max(values)
    if hi == lo:
        return SPARK_RAMP[len(SPARK_RAMP) // 2] * len(values)
    span = hi - lo
    return "".join(
        SPARK_RAMP[max(0, min(len(SPARK_RAMP) - 1, int((v