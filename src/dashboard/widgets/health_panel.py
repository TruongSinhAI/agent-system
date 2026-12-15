```python
#!/usr/bin/env python3
"""
health_panel.py — HealthPanel dashboard widget for the agent/KB system.

Four tiles:
  1. Success Rate      — raw vs verified, with a 7-day sparkline
  2. Throughput        — tasks/day with 7d and 30d moving averages
  3. Knowledge Growth  — entry count, new this week, retrieval hit-rate
  4. Attention Queue   — top 5 items needing human review, ranked by
                         (unverified tasks + low-confidence KB entries
                          + p95 duration outliers)

Usage:
    system dashboard --port 8080     # serve HTML dashboard on :8080
    system dashboard --once          # print plain-text snapshot (cron/CI)

The module is self-contained: it degrades gracefully to a synthetic
in-memory data source when no backing store is configured, so it can be
wired up before the persistence layer lands.

System Health & Throughput
--------------------------
This module also ships a second widget — ``system-health-throughput`` —
which renders four panels:

  1. 7-day task volume sparkline
  2. success-rate trend alongside the efficiency_score distribution
  3. knowledge base growth chart with the top 5 most-reused recipes
  4. a "wasteful successes" list sourced from ``metrics/anomalies.jsonl``

It registers itself with ``src.dashboard.registry`` (best-effort; the
import is optional so the module stays standalone) and exposes a JSON
endpoint at ``/api/health`` for programmatic polling.

    curl -s http://localhost:8080/api/health | jq .

Health Panel
------------
A third widget — ``health-panel`` — renders four panels:

  1. throughput sparkline of tasks/hour over the last 24 hours
  2. p50 / p95 / p99 duration per top-5 task_type
  3. near-miss count by kind over 7 days
  4. knowledge base growth curve with hit-rate — recipes retrieved and
     actually used vs. retrieved and ignored — plus a red flag when the
     hit-rate falls below 40% for two consecutive days.

    curl -s http://localhost:8080/api/health-panel | jq .
"""

from __future__ import annotations

import argparse
import html
import json
import os
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

SPARK_BLOCKS = "▁▂▃▄▅▆▇█"

SUCCESS_WINDOW_DAYS = 7
THROUGHPUT_SHORT_MA = 7
THROUGHPUT_LONG_MA = 30
KB_WEEK_DAYS = 7

ATTENTION_TOP_N = 5

# Attention queue weights (tunable via env or CLI).
W_UNVERIFIED = float(os.environ.get("HP_W_UNVERIFIED", "3.0"))
W_LOW_CONFIDENCE = float(os.environ.get("HP_W_LOWCONF", "2.0"))
W_DURATION_OUTLIER = float(os.environ.get("HP_W_OUTLIER", "1.5"))

LOW_CONFIDENCE_THRESHOLD = float(os.environ.get("HP_LOWCONF", "0.60"))
DURATION_OUTLIER_PCT = float(os.environ.get("HP_OUTLIER_PCT", "95"))

# --------------------------------------------------------------------------
# System Health & Throughput constants
# --------------------------------------------------------------------------

WIDGET_ID = "system-health-throughput"
WIDGET_TITLE = "System Health & Throughput"
WIDGET_PRIORITY = 20
WIDGET_TAGS = ("health", "throughput", "knowledge-base", "anomalies")

VOLUME_WINDOW_DAYS = 7
SUCCESS_TREND_DAYS = 14
EFFICIENCY_BINS = 10
KB_GROWTH_WINDOW_DAYS = 30
TOP_RECIPES_N = 5
WASTEFUL_SUCCESS_LIMIT = 10

ANOMALIES_PATH = os.environ.get("HP_ANOMALIES_PATH", "metrics/anomalies.jsonl")
WASTEFUL_KINDS = frozenset(
    {
        "wasteful_success",
        "wasteful-success",
        "success_with_waste",
    }
)

# --------------------------------------------------------------------------
# Health Panel constants
# --------------------------------------------------------------------------

HP_WIDGET_ID = "health-panel"
HP_WIDGET_TITLE = "Health Panel"
HP_WIDGET_PRIORITY = 25
HP_WIDGET_TAGS = ("health", "throughput", "latency", "knowledge-base")

HP_THROUGHPUT_HOURS = 24
HP_DURATION_TOP_N = 5
HP_NEAR_MISS_WINDOW_DAYS = 7
HP_KB_GROWTH_WINDOW_DAYS = 30
HP_HIT_RATE_FLOOR = float(os.environ.get("HP_HIT_RATE_FLOOR", "0.40"))
HP_HIT_RATE_FLAG_DAYS = 2

NEAR_MISS_KINDS = (
    "retried_after_error",
    "partial_output",
    "timeout_recovered",
    "schema_mismatch",
    "empty_result",
)

# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# Small formatting helpers
# --------------------------------------------------------------------------


def sparkline(values: Sequence[float]) -> str:
    """Render a unicode sparkline; empty input yields an empty string."""
    if not values:
        return ""
    lo, hi = min(values), max(values)
    span = hi - lo
    out: List[str] = []
    for v in values:
        if span <= 0:
            idx = len(SPARK_BLOCKS) // 2
        else:
            idx = int(round((v - lo) / span * (len(SPARK_BLOCKS) - 1)))
        out.append(SPARK_BLOCKS[idx])
    return "".join(out)


def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile; 0.0 for empty input."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * max(0.0, min(1.0, pct))
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return float(ordered[lo] * (1 - frac) + ordered[hi] * frac)


def fmt_int(value: float) -> str:
    return f"{int(round(value)):,}"


def fmt_pct(value: float, digits: int =