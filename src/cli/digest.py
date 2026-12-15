#!/usr/bin/env python3
"""`system digest` — daily compounding report CLI.

Prints (or writes) a one-screen daily digest covering:
  * tasks/day with a 7-day trend vs. the prior period
  * success rate
  * suspect rate (from silent_failure_detector)
  * top 10 task_signatures by volume, with p50 / p95 latency per signature
  * estimated cost (tokens + dollars) for the window
  * the 5 most-reused KB entries

The report is written to reports/digest-YYYY-MM-DD.md and can be emitted as
JSON with --json for piping.  It can also be installed as a daily cron job
with --install-cron (06:00 local time by default).

Usage:
    system digest [--period 1d|7d|30d] [--days N] [--json] [--out DIR]
                  [--stdout-only] [--install-cron] [--cron-time HH:MM]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

REPORT_DIR = os.environ.get("DIGEST_REPORT_DIR", "reports")
PERIODS = ("1d", "7d", "30d")
TOP_TASK_TYPES = 5
TOP_REUSED_KB = 5
TOP_SIGNATURES = 10
TREND_DAYS = 7
DEFAULT_CRON_TIME = "06:00"
CRON_MARKER = "# system digest"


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


# --------------------------------------------------------------------------
# statistics helpers
# --------------------------------------------------------------------------


def percentile(values: Sequence[float], q: float) -> Optional[float]:
    """Linear-interpolated percentile. q in [0, 100]. Returns None for empty input."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * (q / 100.0)
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return ordered[lo] * (1 - frac) + ordered[hi] * frac


def safe_div(numerator: float, denominator: float) -> Optional[float]:
    return numerator / denominator if denominator else None


def pct_change(current: float, prior: float) -> Optional[float]:
    if not prior:
        return None
    return (current - prior) / prior * 100.0


def fmt_pct(value: Optional[float], digits: int = 1) -> str:
    if value is None:
        return "n/a"
    return f"{value:+.{digits}f}%"


def fmt_rate(value: Optional[float], digits: int = 1) -> str:
    if value is None:
        return "n/a"
    return f"{value * 100.0:.{digits}f}%"


def fmt_num(value: Optional[float], digits: int = 2) -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}"


def fmt_int(value: Optional[int]) -> str:
    if value is None:
        return "n/a"
    return f"{value:,}"


def fmt_money(value: Optional[float]) -> str:
    if value is None:
        return "n/a"
    return f"${value:,.2f}"


# --------------------------------------------------------------------------
# data model
# --------------------------------------------------------------------------


@dataclass
class TaskRecord:
    task_id: str
    task_type: str
    created_at: datetime
    success: bool
    quality_score: Optional[float] = None
    latency_ms: Optional[float] = None
    tokens: int = 0
    cost: float = 0.0
    task_signature: Optional[str] = None
    suspect: Optional[bool] = None

    def signature(self) -> str:
        return self.task_signature or self.task_type


@