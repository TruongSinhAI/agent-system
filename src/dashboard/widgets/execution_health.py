"""Execution Health: daily metrics rollup job + four-panel dashboard widget.

Panels
  1. p50/p95 task latency trend over the last 7 days
  2. retry-and-recovery count per day
  3. token / cost per task, broken down by task_type
  4. top-5 slowest task types

Backed by `metrics rollup`, which folds raw traces into one JSON line per day in
metrics/daily.jsonl so trends survive raw-trace rotation.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable, Iterator, Sequence

METRICS_PATH = Path(os.environ.get("EXEC_HEALTH_METRICS", "metrics/daily.jsonl"))
TREND_DAYS = 7
TOP_N_SLOW = 5


# --------------------------------------------------------------------------
# records
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TraceRecord:
    """One finished task execution, as emitted by the tracer."""

    task_type: str
    day: str  # YYYY-MM-DD (UTC)
    latency_ms: float
    tokens: int = 0
    cost: float = 0.0
    retries: int = 0
    recovered: bool = False  # a retry was attempted and the task ultimately succeeded


@dataclass
class TaskTypeAggregate:
    count: int = 0
    latencies: list[float] = field(default_factory=list)
    tokens: int = 0
    cost: float = 0.0

    @property
    def p50_ms(self) -> float:
        return percentile(self.latencies, 50)

    @property
    def p95_ms(self) -> float:
        return percentile(self.latencies, 95)

    @property
    def mean_ms(self) -> float:
        return sum(self.latencies) / len(self.latencies) if self.latencies else 0.0

    @property
    def tokens_per_task(self) -> float:
        return self.tokens / self.count if self.count else 0.0

    @property
    def cost_per_task(self) -> float:
        return self.cost / self.count if self.count else 0.0


@dataclass
class DailyAggregate:
    """One line of metrics/daily.jsonl."""

    date: str
    tasks: int = 0
    p50_latency_ms: float = 0.0
    p95_latency_ms: float = 0.0
    retries: int = 0
    recoveries: int = 0
    tokens: int = 0
    cost: float = 0.0
    by_task_type: dict[str, dict] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(
            {
                "date": self.date,
                "tasks": self.tasks,
                "p50_latency_ms": round(self.p50_latency_ms, 3),
                "p95_latency_ms": round(self.p95_latency_ms, 3),
                "retries": self.retries,
                "recoveries": self.recoveries,
                "tokens": self.tokens,
                "cost": round(self.cost, 6),
                "by_task_type": self.by_task_type,
            },
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, raw: str) -> "DailyAggregate":
        obj = json.loads(raw)
        return cls(
            date=obj["date"],
            tasks=obj.get("tasks", 0),
            p50_latency_ms=obj.get("p50_latency_ms", 0.0),
            p95_latency_ms=obj.get("p95_latency_ms", 0.0),
            retries=obj.get("retries", 0),
            recoveries=obj.get("recoveries", 0),
            tokens=obj.get("tokens", 0),
            cost=obj.get("cost", 0.0),
            by_task_type=obj.get("by_task_type", {}),
        )


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def percentile(values: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile; 0.0 for an empty sample."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = max(0, min(len(ordered) - 1, int(round(pct / 100.0 * (len(ordered) - 1)))))
    return float(ordered[rank])


def fold(traces: Iterable[TraceRecord]) -> dict[str, DailyAggregate]:
    """Group traces by day and reduce each day to a DailyAggregate."""
    days: dict[str, DailyAggregate] = defaultdict(lambda: DailyAggregate(date=""))
    buckets: dict[str, dict[str, TaskTypeAggregate]] = defaultdict(lambda: defaultdict(TaskTypeAggregate))

    for t in traces:
        day = days[t.day]
        day.date = t.day
        day.tasks += 1
        day.retries += t.retries
        day.recoveries += 1 if (t.recovered and t.retries) else 0
        day.tokens += t.tokens
        day.cost += t.cost

        tt = buckets[t.day][t.task_type]
        tt.count += 1
        tt.latencies.append(t.latency_ms)
        tt.tokens += t.tokens
        tt.cost += t.cost

    for day_key, day in days.items():
        all_lat: list[float] = []
        for tt in buckets[day_key].values():
            all_lat.extend(tt.latencies)
        day.p50_latency_ms = percentile(all_lat, 50)
        day.p95_latency_ms = percentile(all_lat, 95)
        day.by_task_type = {
            name: {
                "count": tt.count,
                "p50_latency_ms": round(tt.p50_ms, 3),
                "p95_latency_ms": round(tt.p95_ms, 3),
                "mean_latency_ms": round(tt.mean_ms, 3),
                "tokens_per_task": round(tt.tokens_per_task, 3),
                "cost_per_task": round(tt.cost_per_task, 6),
            }
            for name, tt in sorted(buckets[day_key].items())
        }

    return dict(days)


# --------------------------------------------------------------------------
# rollup job
# --------------------------------------------------------------------------


def read_traces(paths: Sequence[Path]) -> Iterator[TraceRecord]:
   