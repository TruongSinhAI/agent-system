#!/usr/bin/env python3
"""`agent digest` — daily compounding report CLI.

Prints (or writes) a one-screen daily digest covering:
  * task volume and an hour-of-day histogram
  * p50 / p95 / p99 duration
  * token spend and cost estimate
  * top-10 task types by volume
  * a near-miss list (tasks that succeeded but retried, took >2x p95 duration,
    or exceeded the token budget)
  * a "no-signal" banner when failures == 0

The report is written to reports/digest-YYYY-MM-DD.md and can be emitted as
JSON with --format json for piping.  It can also be installed as a daily cron
job with --install-cron (06:00 local time by default); the cron job appends to
reports/digest-YYYY-MM-DD.md and opens a PR whenever p95 duration rises more
than 25% versus the trailing 7-day mean.

Usage:
    agent digest [--since 24h|7d|30d] [--format md|json] [--out DIR]
                 [--stdout-only] [--append] [--install-cron]
                 [--cron-time HH:MM] [--token-budget N]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from statistics import mean, median
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

REPORT_DIR = os.environ.get("DIGEST_REPORT_DIR", "reports")
PERIODS = ("1d", "7d", "30d")
TOP_TASK_TYPES = 5
TOP_REUSED_KB = 5
TOP_SIGNATURES = 10
TREND_DAYS = 7
DEFAULT_CRON_TIME = "06:00"
CRON_MARKER = "# system digest"

# --- `agent digest` specifics -------------------------------------------------
SINCE_CHOICES = ("24h", "7d", "30d")
SINCE_HOURS = {"24h": 24, "7d": 168, "30d": 720}
FORMAT_CHOICES = ("md", "json")
DIGEST_TOP_TASK_TYPES = 10
NEAR_MISS_DURATION_MULTIPLIER = 2.0
DEFAULT_TOKEN_BUDGET = 4_000
P95_REGRESSION_PCT = 25.0
TRAILING_MEAN_DAYS = 7
NO_SIGNAL_BANNER = "> **no-signal** — 0 failures in this window; nothing to compound on."


# --------------------------------------------------------------------------
# period handling
# --------------------------------------------------------------------------

_PERIOD_DAYS = {"1d": 1, "7d": 7, "30d": 30}


def period_days(period: str) -> int:
    try:
        return _PERIOD_DAYS[period]
    except KeyError:
        raise SystemExit(f"error: --period must be one of {', '.join(PERIODS)} (got {period!r})")


def period_window(period: str, now: datetime) -> tuple[datetime, datetime]:
    """Return (start, end) for the current period and the immediately prior period."""
    days = period_days(period)
    end = now
    start = end - timedelta(days=days)
    prior_start = start - timedelta(days=days)
    return start, end, prior_start


def resolve_window(period: str, days: Optional[int], now: datetime) -> tuple[datetime, datetime, datetime]:
    """--days N overrides --period; the trend window is always TREND_DAYS wide."""
    if days is not None:
        if days <= 0:
            raise SystemExit(f"error: --days must be positive (got {days})")
        end = now
        start = end - timedelta(days=days)
    else:
        start, end, _ = period_window(period, now)
    prior_start = start - timedelta(days=TREND_DAYS)
    return start, end, prior_start


def since_hours(since: str) -> int:
    try:
        return SINCE_HOURS[since]
    except KeyError:
        raise SystemExit(f"error: --since must be one of {', '.join(SINCE_CHOICES)} (got {since!r})")


def resolve_since_window(since: str, now: datetime