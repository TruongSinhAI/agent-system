"""sysctl — system control CLI.

Adds the ``dashboard`` subcommand: a terminal dashboard with four panels.

  1. 7-day sparkline of tasks/day plus quality p50/p95
  2. knowledge base growth curve and kb_hit rate
  3. top-10 intents by volume with average latency and cost
  4. soft-failure list with task_id and triggering metric

Flags:
  --json        emit machine-readable JSON instead of the rendered dashboard
  --watch N     re-render every N seconds (0 = once)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

SPARK_RAMP = "▁▂▃▄▅▆▇█"

DAYS = 7
TOP_INTENTS = 10
DEFAULT_WIDTH = 100
SOFT_FAILURE_METRICS = (
    "quality_score",
    "kb_hit",
    "latency_ms",
    "cost_usd",
    "retries",
)


# --------------------------------------------------------------------------
# data access
# --------------------------------------------------------------------------


@dataclass
class TaskRow:
    task_id: str
    day: date
    intent: str
    quality: float
    latency_ms: float
    cost_usd: float
    kb_hit: bool
    soft_failure: Optional[str] = None


@dataclass
class KbPoint:
    day: date
    documents: int
    hits: int
    queries: int


@dataclass
class DashboardData:
    tasks: List[TaskRow] = field(default_factory=list)
    kb: List[KbPoint] = field(default_factory=list)


def load_data(store: Optional[Any] = None) -> DashboardData:
    """Pull task + kb rows. ``store`` may override the default backend."""
    if store is None:
        return DashboardData()
    if callable(store):
        return store()
    return store


# --------------------------------------------------------------------------
# primitives
# --------------------------------------------------------------------------


def sparkline(values: Sequence[float], width: int = 0) -> str:
    vals = list(values)
    if not vals:
        return ""
    if width and len(vals) > width:
        vals = vals[-width:]
    lo, hi = min(vals), max(vals)
    span = hi - lo
    if span <= 0:
        return SPARK_RAMP[3] * len(vals)
    out = []
    for v in vals:
        idx = int((v - lo) / span * (len(SPARK_RAMP) - 1))
        out.append(SPARK_RAMP[max(0, min(len(SPARK_RAMP) - 1, idx))])
    return "".join(out)


def pct(n: float, d: float) -> float:
    return 0.0 if not d else round(100.0 * n / d, 1)


def percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))
    return round(s[k], 3)


def day_range(end: Optional[date] = None, n: int = DAYS) -> List[date]:
    end = end or date.today()
    return [end - timedelta(days=n - 1 - i) for i in range(n)]


# --------------------------------------------------------------------------
# aggregation
# --------------------------------------------------------------------------


def panel_throughput(data: DashboardData, days: Sequence[date]) -> Dict[str, Any]:
    by_day: Dict[date, List[TaskRow]] = {d: [] for d in days}
    for t in data.tasks:
        if t.day in by_day:
            by_day[t.day].append(t)
    counts = [len(by_day[d]) for d in days]
    p50 = [percentile([t.quality for t in by_day[d]], 0.50) for d in days]
    p95 = [percentile([t.quality for t in by_day[d]], 0.95) for d in days]
    return {
        "days": [d.isoformat() for d in days],
        "tasks_per_day": counts,
        "tasks_spark": sparkline(counts),
        "quality_p50": p50,
        "quality_p95": p95,
        "quality_p50_spark": sparkline(p50),
        "quality_p95_spark": sparkline(p95),
        "total": sum(counts),
    }


def panel_knowledge(data: DashboardData, days: Sequence[date]) -> Dict[str, Any]:
    by_day = {p.day: p for p in data.kb}
    series = [by_day.get(d) for d in days]
    docs = [p.documents if p else 0 for p in series]
    hits = [p.hits if p else 0 for p in series]
    queries = [p.queries if p else 0 for p in series]
    rates = [pct(h, q) for h, q in zip(hits, queries)]
    growth = docs[-1] - docs[0] if len(docs) > 1 else 0
    return {
        "days": [d.isoformat() for d in days],
        "documents": docs,
        "growth_curve": sparkline(docs),
        "kb_hit_rate": rates,
        "kb_hit_spark": sparkline(rates),
        "kb_hit_rate_avg": round(sum(rates) / len(rates), 1) if rates else 0.0,
        "net_growth": growth,
    }


def panel_intents(data: DashboardData) -> Dict[str, Any]:
    agg: Dict[str, Dict[str, float]] = {}
    for t in data.tasks:
        a = agg.setdefault(t.intent, {"n": 0, "lat": 0.0, "cost": 0.0})
        a["n"] += 1
        a["lat"] += t.latency_ms
        a["cost"] += t.cost_usd
    rows = []
    for intent, a in agg.items():
        rows.append(
            {
                "intent": intent,
                "volume": int(a["n"]),
                "avg_latency_ms": round(a["lat"] / a["n"], 1),
                "avg_cost_usd": round(a["cost"] / a["n"], 4),
                "total_cost_usd": round(a["cost"], 4),
            }
        )
    rows.sort(key=lambda r: r["volume"], reverse=True)
    return {"top": rows[:TOP_INTENTS]}


def panel_soft_failures(data: DashboardData) -> Dict[str, Any]:
    rows = [
        {
            "task_id": t.task_id,
            "metric": t.soft_failure,
            "day": t.day.isoformat(),
            "intent": t.intent,
        }
        for t in data.tasks
        if t.soft_failure
    ]
    rows.sort(key=lambda r: r["day"], reverse=True)
    return {"failures": rows, "count