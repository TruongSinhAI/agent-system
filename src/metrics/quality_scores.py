"""
metrics.py — task execution metrics beyond binary success.

Signals computed per task type:
  * latency p50 / p95
  * token usage and cost per task (avg and total)
  * retry-and-recover count (tasks that succeeded only after a retry)
  * silent_degradation flag: set when a task type's average latency for the
    day exceeds its 7-day rolling mean by more than 40%

Output:
  metrics/daily/YYYY-MM-DD.json   (written alongside the existing success-rate
                                   counter file metrics/daily/YYYY-MM-DD.success)

CLI:
  metrics report --today
  metrics report --date 2024-05-01
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

METRICS_DIR = Path(os.environ.get("METRICS_DIR", "metrics"))
DAILY_DIR = METRICS_DIR / "daily"
EVENTS_DIR = METRICS_DIR / "events"

DEGRADATION_THRESHOLD = 0.40  # >40% above the 7-day rolling mean
ROLLING_WINDOW_DAYS = 7

# USD per token, per model. Override with COST_TABLE env JSON.
DEFAULT_COST_PER_TOKEN = {
    "default": 0.000002,
}


# --------------------------------------------------------------------------
# Event model
# --------------------------------------------------------------------------

@dataclass
class TaskEvent:
    """One completed (or failed) task execution."""

    task_type: str
    task_id: str
    started_at: datetime
    finished_at: datetime
    attempts: int = 1
    succeeded: bool = True
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = "default"

    @property
    def latency_ms(self) -> float:
        return (self.finished_at - self.started_at).total_seconds() * 1000.0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def recovered(self) -> bool:
        """Succeeded, but only after more than one attempt."""
        return self.succeeded and self.attempts > 1

    @staticmethod
    def from_dict(raw: dict) -> "TaskEvent":
        return TaskEvent(
            task_type=raw["task_type"],
            task_id=raw.get("task_id", ""),
            started_at=_parse_ts(raw["started_at"]),
            finished_at=_parse_ts(raw["finished_at"]),
            attempts=int(raw.get("attempts", 1)),
            succeeded=bool(raw.get("succeeded", True)),
            input_tokens=int(raw.get("input_tokens", 0)),
            output_tokens=int(raw.get("output_tokens", 0)),
            model=raw.get("model", "default"),
        )


def _parse_ts(value) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


# --------------------------------------------------------------------------
# Statistics helpers
# --------------------------------------------------------------------------

def percentile(values: Sequence[float], pct: float) -> Optional[float]:
    """Nearest-rank percentile; None for an empty series."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = pct / 100.0 * (len(ordered) - 1)
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    frac = rank - low
    return float(ordered[low] * (1 - frac) + ordered[high] * frac)


def cost_of(tokens: int, model: str, table: Dict[str, float]) -> float:
    rate = table.get(model, table.get("default", 0.0))
    return tokens * rate


# --------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------

@dataclass
class TypeStats:
    count: int = 0
    latencies: List[float] = field(default_factory=list)
    tokens: List[int] = field(default_factory=list)
    cost: float = 0.0
    retries: int = 0
    recovered: int = 0
    failures: int = 0

    def as_dict(self) -> dict:
        avg = statistics.fmean(self.latencies) if self.latencies else None
        return {
            "tasks": self.count,
            "latency_ms": {
                "avg": round(avg, 2) if avg is not None else None,
                "p50": round(percentile(self.latencies, 50), 2) if self.latencies else None,
                "p95": round(percentile(self.latencies, 95), 2) if self.latencies else None,
            },
            "tokens": {
                "total": sum(self.tokens),
                "avg_per_task": round(statistics.fmean(self.tokens), 2) if self.tokens else None,
            },
            "cost_usd": {
                "total": round(self.cost, 6),
                "avg_per_task": round(self.cost / self.count, 6) if self.count else None,
            },
            "retries": self.retries,
            "retry_and_recover": self.recovered,
            "failures": self.failures,
        }


def aggregate(events: Iterable[TaskEvent], cost_table: Dict[str, float]) -> Dict[str, TypeStats]:
    out: Dict[str, TypeStats] = {}
    for ev in events:
        st = out.setdefault(ev.task_type, TypeStats())
        st.count += 1
        st.latencies.append(ev.latency_ms)
        st.tokens.append(ev.total_tokens)
        st.cost += cost_of(ev.total_tokens, ev.model, cost_table)
        if ev.attempts > 1:
            st.retries += 1
        if ev.recovered:
            st.recovered += 1
        if not ev.succeeded:
            st.failures += 1
    return out


def rolling_mean_latency(history: List[dict], task_type: str, before: date,
                         window: int = ROLLING_WINDOW_DAYS) -> Optional[float]:
    """Average latency for `task_type` over the `window` days preceding `before`."""
    vals: List[float] = []
    for day in history:
        try:
            d = date.fromisoformat(day["date"])
        except (KeyError, ValueError):
            continue
        if not (before - timedelta(days=window) <= d < before):
            continue
        lat = day.get("by_task_type", {}).get(task_type, {}).get("latency_ms", {})
        avg = lat.get("avg")
        if isinstance(avg, (int, float)):
            vals.append(float(avg))
    return statistics.fmean(vals) if vals else None


# --------------------------------------------------------------------------
# Report construction
# --------------------------------------------------------------------------

def build_report(day: date, events: Sequence[TaskEvent],
                 cost_table: Dict[str, float],
                 history: Sequence[dict]) -> dict:
    stats = aggregate(events, cost_table)

    by_task: Dict[str, dict] = {}
    degraded: List[str] = []
    for task_type, st in sorted(stats.items()):
        entry = st.as_dict()
        mean = rolling_mean_latency(list(history), task_type, day)
        avg = entry["latency_ms"]["avg"]
        ratio = None
        flag = False
        if mean and avg is not None and mean > 0:
            ratio = round(avg / mean, 4)
            flag = ratio > 1 + DEGRADATION_THRESHOLD
        entry["rolling_mean_latency_ms_7d"] = round(mean, 2) if mean else None
        entry["latency_vs_rolling_mean"] = ratio
        entry["silent_degradation"] = flag
        if flag:
            degraded.append(task_type)
        by_task[task_type] = entry

    all_lat = [e.latency_ms for e in events]
    all_tokens = [e.total_tokens for e in events]
    total_cost = sum(
        cost_of(e.total_tokens, e.model, cost_table) for e in events
    )
    succeeded = [e for e in events if e.succeeded]

    return {
        "date": day.isoformat(),
        "generated_at": datetime.utcnow