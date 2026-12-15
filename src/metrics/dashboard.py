```python
#!/usr/bin/env python3
"""
metrics — dashboard widget for task-run telemetry.

Renders four panels:
  1. Latency p50/p95/p99 per task_type, with a sparkline of the p95 trend.
  2. token_cost and estimated $ per day, with a 7-day trend.
  3. retry_count histogram.
  4. "Silent failure" panel: tasks that exited 0 but produced empty output,
     sub-threshold output length, or triggered a validator warning.

Usage:
  metrics [--source PATH] [--window DAYS] [--min-bytes N] [--json]

`--json` emits a single machine-readable object on stdout for piping:
  metrics --json | jq '.panels.silent_failures[].task_id'
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence

SPARK_RAMP = " .:-=+*#%@"
CURRENCY = os.environ.get("METRICS_CURRENCY", "USD")
PRICE_PER_1K = float(os.environ.get("METRICS_PRICE_PER_1K", "0.002"))


# --------------------------------------------------------------------------- #
# model
# --------------------------------------------------------------------------- #
@dataclass
class TaskRun:
    task_id: str
    task_type: str
    started_at: str                 # ISO-8601
    duration_s: float
    exit_code: int
    output_bytes: int
    token_cost: int
    retry_count: int
    validator_warnings: List[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# loading
# --------------------------------------------------------------------------- #
def load_runs(path: Optional[str]) -> List[TaskRun]:
    if not path:
        return []
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    rows = raw.get("runs", raw) if isinstance(raw, dict) else raw
    return [
        TaskRun(
            task_id=r["task_id"],
            task_type=r.get("task_type", "unknown"),
            started_at=r["started_at"],
            duration_s=float(r.get("duration_s", 0.0)),
            exit_code=int(r.get("exit_code", 0)),
            output_bytes=int(r.get("output_bytes", 0)),
            token_cost=int(r.get("token_cost", 0)),
            retry_count=int(r.get("retry_count", 0)),
            validator_warnings=list(r.get("validator_warnings", [])),
        )
        for r in rows
    ]


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * (pct / 100.0)
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return ordered[lo] * (1 - frac) + ordered[hi] * frac


def sparkline(values: Sequence[float]) -> str:
    if not values:
        return ""
    lo, hi = min(values), max(values)
    span = hi - lo
    out = []
    for v in values:
        if span <= 0:
            idx = len(SPARK_RAMP) // 2
        else:
            idx = int((v - lo) / span * (len(SPARK_RAMP) - 1))
        out.append(SPARK_RAMP[idx])
    return "".join(out)


def money(amount: float) -> str:
    return f"{CURRENCY} {amount:,.2f}"


def day_of(run: TaskRun) -> str:
    return run.started_at[:10]


def days_back(window: int) -> List[str]:
    today = date.today()
    return [(today - timedelta(days=i)).isoformat() for i in range(window - 1, -1, -1)]


# --------------------------------------------------------------------------- #
# panel 1 — latency per task_type
# --------------------------------------------------------------------------- #
def panel_latency(runs: Sequence[TaskRun], window: int) -> Dict[str, Any]:
    by_type: Dict[str, List[TaskRun]] = defaultdict(list)
    for r in runs:
        by_type[r.task_type].append(r)

    rows = []
    for task_type, group in sorted(by_type.items()):
        durs = [r.duration_s for r in group]
        daily: Dict[str, List[float]] = defaultdict(list)
        for r in group:
            daily[day_of(r)].append(r.duration_s)
        trend = [
            percentile(daily.get(d, []), 95) if daily.get(d) else 0.0
            for d in days_back(window)
        ]
        rows.append(
            {
                "task_type": task_type,
                "runs": len(group),
                "p50_s": round(percentile(durs, 50), 3),
                "p95_s": round(percentile(durs, 95), 3),
                "p99_s": round(percentile(durs, 99), 3),
                "max_s": round(max(durs), 3),
                "p95_trend": [round(v, 3) for v in trend],
                "sparkline": sparkline(trend),
            }
        )
    return {"columns": ["task_type", "runs", "p50", "p95", "p99", "max", "p95 trend"], "rows": rows}


# --------------------------------------------------------------------------- #
# panel 2 — token cost + $ per day, 7-day trend
# --------------------------------------------------------------------------- #
def panel_cost(runs: Sequence[TaskRun], window: int) -> Dict[str, Any]:
    daily: Dict[str, Dict[str, float]] = defaultdict(lambda: {"tokens": 0.0, "runs": 0})
    for r in runs:
        bucket = daily[day_of(r)]
        bucket["tokens"] += r.token_cost
        bucket["runs"] += 1

    days = days_back(window)
    series = []
    for d in days:
        tokens = daily.get(d, {"tokens": 0.0})["tokens"]
        series.append(
            {
                "day": d,
                "tokens": int(tokens),
                "cost": round(tokens / 1000.0 * PRICE_PER_1K, 4),
            }
        )

    total_tokens = sum(s["tokens"] for s in series)
    total_cost = sum(s["cost"] for s in series)
    active = [s for s in series if s["tokens"] > 0]
    return {
        "columns": ["day", "tokens", "cost", "trend"],
        "rows": series,
        "summary": {
            "window_days": window,
            "total_tokens": total_tokens,
            "total_cost": round(total_cost, 2),
            "avg_cost_per_day": round(total_cost / max(len(active), 1), 2),
            "price_per_1k_tokens": PRICE_PER_1K,
            "trend": sparkline([s["tokens"] for s in series]),
        },
    }


# --------------------------------------------------------------------------- #
# panel 3 — retry_count histogram
# --------------------------------------------------------------------------- #
def panel_retries(runs: Sequence[TaskRun]) -> Dict[str, Any]:
    counts: Dict[int, int] = defaultdict(int)
    for r in runs:
        counts[r.retry_count] += 1
    total = sum(counts.values()) or 1
    peak = max(counts.values()) if counts else 0
    rows = []
    for k in sorted(counts):
        bar = "#" * int(round(counts[k] / peak * 30)) if peak else ""
        rows.append(
            {
                "retry_count": k,
                "tasks": counts[k],
                "share_pct": round(counts[k] / total * 100, 1),
                "bar": bar,
            }
        )
    retried = sum(v for k, v in counts.items() if k > 0)
    return {
        "columns": ["retries", "tasks", "share", "distribution"],
        "rows": rows,
        "summary": {
            "total_tasks": total,
            "retried_tasks": retried,
            "retr