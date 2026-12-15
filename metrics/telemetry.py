"""Task telemetry: 4-dimensional task scorecards, daily rollups, and dashboard.

Replaces the old binary success/fail counter with a per-task scorecard that
records four dimensions at once:

    success (bool), latency_ms, token_cost, retry_count, human_correction_count

Every recorded task is appended to the raw event log and folded into a daily
rollup table in `metrics/timeseries.db` (SQLite) so trends are queryable
without replaying raw logs.

`metrics dashboard` renders a 7-day sparkline grid — one row per dimension —
plus a *silent degradation* alert that fires when p95 latency rises by more
than 25% or average retries rise by more than 0.5 while the success rate is
still pinned at 100%.

Only the standard library is used.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "TaskScorecard",
    "ScorecardRecorder",
    "RollupStore",
    "DailyRollup",
    "DimensionSeries",
    "SilentDegradation",
    "Dashboard",
    "sparkline",
    "percentile",
    "render_dashboard",
    "main",
]

DEFAULT_DB_PATH = os.environ.get("METRICS_DB_PATH", os.path.join("metrics", "timeseries.db"))
DEFAULT_JSONL_PATH = os.environ.get("METRICS_JSONL_PATH", os.path.join("metrics", "daily.jsonl"))

#: Days rendered by the dashboard grid.
DASHBOARD_WINDOW_DAYS = 7

#: Silent-degradation thresholds.
P95_LATENCY_RISE_RATIO = 0.25
RETRY_RISE_ABSOLUTE = 0.5

#: Unicode block ramp used for sparklines, low -> high.
SPARKLINE_RAMP = "▁▂▃▄▅▆▇█"

DIMENSIONS: Tuple[str, ...] = ("success", "latency_ms", "token_cost", "retry_count", "human_correction_count")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    day TEXT NOT NULL,
    task_id TEXT NOT NULL,
    task_type TEXT NOT NULL,
    success INTEGER NOT NULL,
    latency_ms REAL NOT NULL,
    token_cost REAL NOT NULL,
    retry_count INTEGER NOT NULL,
    human_correction_count INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_task_events_day ON task_events (day);

CREATE TABLE IF NOT EXISTS daily_rollup (
    day TEXT NOT NULL,
    task_type TEXT NOT NULL,
    tasks INTEGER NOT NULL,
    successes INTEGER NOT NULL,
    latency_p50 REAL NOT NULL,
    latency_p95 REAL NOT NULL,
    latency_max REAL NOT NULL,
    token_cost_sum REAL NOT NULL,
    token_cost_avg REAL NOT NULL,
    retry_sum INTEGER NOT NULL,
    retry_avg REAL NOT NULL,
    correction_sum INTEGER NOT NULL,
    correction_avg REAL NOT NULL,
    PRIMARY KEY (day, task_type)
);
"""


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def percentile(values: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile over an already-ordered-friendly list."""

    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * max(0.0, min(1.0, q))
    low = int(math.floor(pos))
    high = int(math.ceil(pos))
    if low == high:
        return float(ordered[low])
    frac = pos - low
    return float(ordered[low] * (1.0 - frac) + ordered[high] * frac)


def sparkline(values: Sequence[float], width: Optional[int] = None) -> str:
    """Render a sequence as a fixed-width unicode sparkline."""

    if not values:
        return ""
    if width is not None:
        values = list(values)[-width:]
    lo = min(values)
    hi = max(values)
    span = hi - lo
    ramp = SPARKLINE_RAMP
    last = len(ramp) - 1
    if span <= 0:
        # Flat series: render as a mid-line so it is visibly not "empty".
        return ramp[last // 2] * len(values)
    out: List[str] = []
    for v in values:
        idx = int(round((v - lo) / span * last))
