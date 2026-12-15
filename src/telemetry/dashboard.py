"""
dashboard.py — operational metrics widget + JSON endpoint.

Replaces the previous success-rate-only view with:

  * p50 / p95 / p99 task duration
  * tokens-per-task and cost-per-task trends over 7 and 30 days
  * retry count distribution
  * tool-call fan-out per task type
  * top-10 task types by volume and by cost
  * knowledge coverage ratio (tasks matched to an active playbook / total tasks)
  * a saturation flag that greys out success-rate when it has been 100% for 7+ days

Usage:
    dashboard --metrics                 # render the widget to stdout
    dashboard --metrics --window 30     # 30-day window
    dashboard --serve-metrics --port 8080   # GET /metrics
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

WINDOWS = (7, 30)
TOP_N = 10
SATURATION_THRESHOLD_DAYS = 7
SATURATION_SUCCESS_RATE = 1.0

# ANSI helpers (disabled when not a TTY)
GREY = "\x1b[90m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
RESET = "\x1b[0m"


# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #


@dataclass
class TaskRecord:
    """One completed (or failed) task execution."""

    task_id: str
    task_type: str
    started_at: datetime
    duration_s: float
    tokens: int
    cost_usd: float
    retries: int = 0
    tool_calls: int = 0
    playbook_id: Optional[str] = None
    succeeded: bool = True


@dataclass
class Playbook:
    playbook_id: str
    active: bool = True


# --------------------------------------------------------------------------- #
# Aggregation
# --------------------------------------------------------------------------- #


def _percentile(values: Sequence[float], pct: float) -> Optional[float]:
    """Nearest-rank percentile; None when the sample is empty."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = max(0, min(len(ordered) - 1, math.ceil(pct / 100.0 * len(ordered)) - 1))
    return ordered[rank]


def _ratio(numerator: float, denominator: float) -> Optional[float]:
    return numerator / denominator if denominator else None


def _trend(series: List[float]) -> str:
    """Direction of a two-point trend, used for the sparkline arrow."""
    if len(series) < 2 or series[0] == 0:
        return "flat"
    delta = (series[-1] - series[0]) / abs(series[0])
    if delta > 0.05:
        return "up"
    if delta < -0.05:
        return "down"
    return "flat"


ARROWS = {"up": "▲", "down": "▼", "flat": "→"}


def aggregate(
    tasks: Iterable[TaskRecord],
    playbooks: Dict[str, Playbook],
    window_days: int,
    now: Optional[datetime] = None,
) -> dict:
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=window_days)
    in_window = [t for t in tasks if t.started_at >= cutoff]

    durations = [t.duration_s for t in in_window]
    total_tokens = sum(t.tokens for t in in_window)
    total_cost = sum(t.cost_usd for t in in_window)
    total = len(in_window)

    # --- success rate + saturation ---------------------------------------- #
    successes = [t for t in in_window if t.succeeded]
    success_rate = _ratio(len(successes), total)

    # Longest trailing run of consecutive fully-successful days ending today.
    by_day: Dict[datetime.date, List[TaskRecord]] = defaultdict(list)
    for t in tasks:
        by_day[t.started_at.date()].append(t)
    saturation_days = 0
    day = now.date()
    while True:
        rows = by_day.get(day)
        if not rows:
            break
        if all(r.succeeded for r in rows):
            saturation_days += 1
            day -= timedelta(days=1)
        else:
            break
    saturated = (
        saturation_days >= SATURATION_THRESHOLD_DAYS
        and success_rate is not None
        and success_rate >= SATURATION_SUCCESS_RATE
    )

    # --- per-day trends ---------------------------------------------------- #
    def daily(fn) -> List[float]:
        return [
            fn([t for t in tasks if t.started_at.date() == now.date() - timedelta(days=i)])
            for i in range(window_days - 1, -1, -1)
        ]

    tokens_per_task_trend = daily(
        lambda rows: _ratio(sum(r.tokens for r in rows), len(rows)) or 0.0
    )
    cost_per_task_trend = daily(
        lambda rows: _ratio(sum(r.cost_usd for r in rows), len(rows)) or 0.0
    )

    # --- retry distribution ------------------------------------------------ #
    retry_hist = Counter(t.retries for t in in_window)

    # --- fan-out per task type -------------------------------------------- #
    fan_out: Dict[str, List[int]] = defaultdict(list)
    for t in in_window:
        fan_out[t.task_type].append(t.tool_calls)
    fan_out_stats = {
        k: {
            "mean": round(statistics.fmean(v), 2),
            "p95": round(_percentile([float(x) for x in v], 95) or 0.0, 2),
            "max": max(v),
            "tasks": len(v),
        }
        for k, v in sorted(fan_out.items())
    }

    # --- top-N by volume and by cost -------------------------------------- #
    by_type_count = Counter(t.task_type for t in in_window)
    by_type_cost: Dict[str, float] = defaultdict(float)
    for t in in_window:
        by_type_cost[t.task_type] += t.cost_usd

    top_by_volume = [
        {"task_type": k, "count": v, "share": round(v / total, 4) if total else 0.0}
        for k, v in by_type_count.most_common(TOP_N)
    ]
    top_by_cost = [
        {"task_type": k, "cost_usd": round(v, 4)}
        for k, v in sorted(by_type_cost.items(), key=lambda kv: -kv[1])[:TOP_N]
    ]

    # --- knowledge coverage ----------------------------------------------- #
    matched = [
        t
        for t in in_window
        if t.playbook_id is not None and playbooks.get(t.playbook_id, Playbook("")).active
    ]
    coverage = _ratio(len(matched), total)

    return {
        "window_days": window_days,
        "generated_at": now.isoformat(),
        "task_count": total,
        "duration": {
            "p50_s": round(_percentile(durations, 50), 3) if durations else None,
            "p95_s": round(_percentile(durations, 95), 3) if durations else None,
            "