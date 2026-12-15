```python
# src/cli/main.py
"""CLI entry point.

Registers the dashboard command group and the ``quality`` command, which
reports non-binary health metrics that the current dashboard cannot show:

* p50 / p95 task duration
* token cost per task
* average retry count
* tool-call count per task
* a 7-day sparkline for each metric

Default window is 7 days, overridable with ``--days N``.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Sequence

from src.dashboard.widgets import QualityWidget

DEFAULT_DAYS = 7
SPARKLINE_BUCKETS = 7

METRIC_KEYS = (
    "duration_p50_ms",
    "duration_p95_ms",
    "token_cost_per_task",
    "avg_retry_count",
    "tool_calls_per_task",
)


@dataclass
class TaskRecord:
    """Minimal task shape consumed by the quality metrics."""

    day: date
    duration_ms: float
    token_cost: float
    retries: int
    tool_calls: int


@dataclass
class QualityMetrics:
    """Aggregated quality metrics plus per-day sparkline series."""

    window_days: int
    task_count: int
    duration_p50_ms: float = 0.0
    duration_p95_ms: float = 0.0
    token_cost_per_task: float = 0.0
    avg_retry_count: float = 0.0
    tool_calls_per_task: float = 0.0
    sparklines: Dict[str, List[float]] = field(default_factory=dict)
    success_rate: float = 0.0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "window_days": self.window_days,
            "task_count": self.task_count,
            "duration_p50_ms": round(self.duration_p50_ms, 2),
            "duration_p95_ms": round(self.duration_p95_ms, 2),
            "token_cost_per_task": round(self.token_cost_per_task, 2),
            "avg_retry_count": round(self.avg_retry_count, 3),
            "tool_calls_per_task": round(self.tool_calls_per_task, 3),
            "success_rate": round(self.success_rate, 4),
            "sparklines": {
                key: [round(value, 3) for value in series]
                for key, series in self.sparklines.items()
            },
        }


def _percentile(values: Sequence[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def _bucket_by_day(
    records: Iterable[TaskRecord], start: date, days: int
) -> List[List[TaskRecord]]:
    buckets: List[List[TaskRecord]] = [[] for _ in range(days)]
    for record in records:
        offset = (record.day - start).days
        if 0 <= offset < days:
            buckets[offset].append(record)
    return buckets


def compute_quality_metrics(
    records: Iterable[TaskRecord],
    days: int = DEFAULT_DAYS,
    end: date | None = None,
) -> QualityMetrics:
    """Aggregate ``records`` over the trailing ``days``-day window."""
    window = max(1, days)
    end_day = end or date.today()
    start = end_day - timedelta(days=window - 1)

    durations: List[float] = []
    token_costs: List[float] = []
    retries: List[int] = []
    tool_calls: List[int] = []
    successes = 0
    total = 0

    for record in records:
        if not (start <= record.day <= end_day):
            continue
        total += 1
        durations.append(record.duration_ms)
        token_costs.append(record.token_cost)
        retries.append(record.retries)
        tool_calls.append(record.tool_calls)
        if record.retries == 0:
            successes += 1

    daily = _bucket_by_day(records, start, window)
    sparklines = {
        "duration_p50_ms": [
            _percentile([r.duration_ms for r in bucket], 0.50) for bucket in daily
        ],
        "duration_p95_ms": [
            _percentile([r.duration_ms for r in bucket], 0.95) for bucket in daily
        ],
        "token_cost_per_task": [
            statistics.fmean([r.token_cost for r in bucket]) if bucket else 0.0
            for bucket in daily
        ],
        "avg_retry_count": [
            statistics.fmean([r.retries for r in bucket]) if bucket else 0.0
            for bucket in daily
        ],
        "tool_calls_per_task": [
            statistics.fmean([r.tool_calls for r in bucket]) if bucket else 0.0
            for bucket in daily
        ],
    }

    return QualityMetrics(
        window_days=window,
        task_count=total,
        duration_p50_ms=_percentile(durations, 0.50),
        duration_p95_ms=_percentile(durations, 0.95),
        token_cost_per_task=statistics.fmean(token_costs) if token_costs else 0.0,
        avg_retry_count=statistics.fmean(retries) if retries else 0.0,
        tool_calls_per_task=statistics.fmean(tool_calls) if tool_calls else 0.0,
        sparklines=sparklines,
        success_rate=(successes / total) if total else 0.0,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dashboard")
    group = parser.add_subparsers(dest="command", required=True)

    group.add_parser("show", help="Render the existing dashboard.")

    quality = group.add_parser(
        "quality",
        help="Report non-binary health metrics (p50/p95 duration, token cost, "
        "retries, tool calls) with per-day sparklines.",
    )
    quality.add_argument(
        "--days",
        type=int,
        default=DEFAULT_DAYS,
        help=f"Trailing window in days (default {DEFAULT_DAYS}).",
    )
    quality.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of the rendered widget.",
    )
    return parser


def _render(metrics: QualityMetrics) -> str:
    widget = QualityWidget(
        duration_p50_ms=metrics.duration_p50_ms,
        duration_p95_ms=metrics.duration_p95_ms,
        token_cost_per_task=metrics.token_cost_per_task,
        avg_retry_count=metrics.avg_retry_count,
        tool_calls_per_task=metrics.tool