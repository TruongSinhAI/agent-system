```python
"""Task breakdown widget for the dashboard, plus the CLI surface for the same data.

The dashboard's headline KPI is a flat "100% success" figure. That number is
true and nearly useless: it hides which task types are healthy, how latency is
distributed, what the work costs, and how much of it only succeeded because a
retry saved it. `TaskBreakdownWidget` renders those four hidden panels.

The identical aggregation is exposed on the command line:

    metrics report --group-by task_type --window 7d
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence

WINDOW_ALIASES = {
    "1h": timedelta(hours=1),
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}

# Latency percentiles rendered by panel (2).
LATENCY_PERCENTILES = (50, 95, 99)


@dataclass(frozen=True)
class TaskRecord:
    """One completed (or failed) task execution."""

    task_type: str
    category: str
    started_at: datetime
    latency_ms: float
    tokens: int
    cost_usd: float
    attempts: int
    succeeded: bool

    @property
    def recovered(self) -> bool:
        """Succeeded, but only after at least one retry."""
        return self.succeeded and self.attempts > 1


@dataclass
class TaskTypeStats:
    """Aggregated view of one task type over a window."""

    task_type: str
    category: str
    total: int = 0
    succeeded: int = 0
    failed: int = 0
    latencies: List[float] = field(default_factory=list)
    tokens: int = 0
    cost_usd: float = 0.0
    retries: int = 0
    recovered: int = 0

    @property
    def success_rate(self) -> float:
        return (self.succeeded / self.total) if self.total else 0.0

    def percentile(self, p: float) -> float:
        if not self.latencies:
            return 0.0
        ordered = sorted(self.latencies)
        if len(ordered) == 1:
            return ordered[0]
        rank = (len(ordered) - 1) * (p / 100.0)
        low = int(rank)
        high = min(low + 1, len(ordered) - 1)
        frac = rank - low
        return ordered[low] + (ordered[high] - ordered[low]) * frac

    def as_row(self) -> Dict[str, object]:
        return {
            "task_type": self.task_type,
            "category": self.category,
            "total": self.total,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "success_rate": round(self.success_rate, 4),
            "latency_p50_ms": round(self.percentile(50), 2),
            "latency_p95_ms": round(self.percentile(95), 2),
            "latency_p99_ms": round(self.percentile(99), 2),
            "tokens": self.tokens,
            "cost_usd": round(self.cost_usd, 6),
            "retries": self.retries,
            "recovered": self.recovered,
        }


def aggregate(records: Iterable[TaskRecord]) -> Dict[str, TaskTypeStats]:
    """Group records by task type and compute every panel's inputs."""
    buckets: Dict[str, TaskTypeStats] = defaultdict(
        lambda: TaskTypeStats(task_type="", category="")
    )
    for rec in records:
        stats = buckets[rec.task_type]
        if not stats.task_type:
            stats.task_type = rec.task_type
            stats.category = rec.category
        stats.total += 1
        stats.succeeded += int(rec.succeeded)
        stats.failed += int(not rec.succeeded)
        stats.latencies.append(rec.latency_ms)
        stats.tokens += rec.tokens
        stats.cost_usd += rec.cost_usd
        stats.retries += max(0, rec.attempts - 1)
        stats.recovered += int(rec.recovered)
    return dict(buckets)


def day_over_day_delta(
    today: Dict[str, TaskTypeStats], yesterday: Dict[str, TaskTypeStats]
) -> Dict[str, float]:
    """Relative cost change per task type, day over day (0.0 when no baseline)."""
    deltas: Dict[str, float] = {}
    for task_type, stats in today.items():
        base = yesterday.get(task_type)
        base_cost = base.cost_usd if base else 0.0
        deltas[task_type] = 0.0 if base_cost == 0 else (stats.cost_usd - base_cost) / base_cost
    return deltas


class TaskBreakdownWidget:
    """Four panels that decompose the flat 100% success KPI.

    Panel 1: success rate per task type / category.
    Panel 2: p50 / p95 / p99 latency per task type.
    Panel 3: token cost per task type with day-over-day delta.
    Panel 4: retry-and-recover count (succeeded only after a retry).
    """

    TITLE = "Task breakdown"

    def __init__(
        self,
        records: Sequence[TaskRecord],
        prior_day_records: Sequence[TaskRecord] = (),
        window: str = "7d",
    ) -> None:
        self.records = list(records)
        self.prior_day_records = list(prior_day_records)
        self.window = window

    def panels(self) -> Dict[str, List[Dict[str, object]]]:
        today = aggregate(self.records)
        yesterday = aggregate(self.prior_day_records)
        deltas = day_over_day_delta(today, yesterday)
        rows = [stats.as_row() for stats in today.values()]

        return {
            "success_rate_by_task_type": sorted(
                rows, key=lambda r: (-r["success_rate"], r["task_type"])
            ),
            "latency_percentiles_by_task_type": sorted(
                rows, key=lambda r: -r["latency_p99_ms"]
            ),
            "token_cost_by_task_type": [
                {
                    "task_type": r["task_type"],
                    "tokens": r["tokens"],
                    "cost_usd": r["cost_usd"],
                    "dod_delta": round(deltas.get(r["task_type"], 0.0), 4),
                }
                for r in sorted(rows, key=lambda r: -r["cost_usd"])
            ],
            "retry_and_recover": [
                {
                    "task_type": r["task_type"],
                    "retries": r["retries"],
                    "recovered": r["recovered"],
                    "recovered_share": (
                        round(r["recovered"] / r["total"], 4) if r["total"] else 0.0
                    ),
                }
                for r in sorted(rows, key=lambda r: -r["recovered"])
            ],
        }

    def render(self) -> str:
        p = self.panels()
        out = [f"{self.TITLE} (window={self.window})"]
        out.append("")
        out.append("Success rate by task type")
        for row in p["success_rate_by_task_type"]:
            out.append(
                f"  {row['task_type']:<24} {row['success_rate']:>7.2%}  "
                f"({row['succeeded']}/{row['total']}) [{row['category']}]"
            )
        out.append("")
        out.append("Latency percentiles by task type (ms)")
        for row in p["latency_percentiles_by_task_type"]:
           