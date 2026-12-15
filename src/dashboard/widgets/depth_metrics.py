```python
"""Task Depth dashboard widget.

Supplements the binary success-rate panel with duration distribution,
throughput, shallow-success ratio, and retry-count histogram metrics.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Callable, Dict, Iterable, List, Optional, Sequence

from dashboard.registry import WidgetRegistry, WidgetSpec, WidgetRenderContext

SHALLOW_OUTPUT_LENGTH_THRESHOLD = 512
SPARKLINE_DAYS = 7
HISTOGRAM_BUCKETS = (0, 1, 2, 3, 5, 10)


@dataclass(frozen=True)
class TaskRecord:
    task_type: str
    duration_ms: float
    succeeded: bool
    tool_calls: int
    retries: int
    output_length: int
    finished_at: date


@dataclass
class DurationStats:
    p50: float = 0.0
    p95: float = 0.0
    p99: float = 0.0
    count: int = 0


@dataclass
class TaskDepthSnapshot:
    per_task_type: Dict[str, DurationStats] = field(default_factory=dict)
    throughput_sparkline: List[int] = field(default_factory=list)
    shallow_success_ratio: float = 0.0
    shallow_success_count: int = 0
    retry_histogram: Dict[int, int] = field(default_factory=dict)


def percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * q
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return float(ordered[int(pos)])
    frac = pos - low
    return float(ordered[low] * (1 - frac) + ordered[high] * frac)


def duration_stats(values: Sequence[float]) -> DurationStats:
    return DurationStats(
        p50=percentile(values, 0.50),
        p95=percentile(values, 0.95),
        p99=percentile(values, 0.99),
        count=len(values),
    )


def is_shallow_success(record: TaskRecord) -> bool:
    return (
        record.succeeded
        and record.tool_calls == 0
        and record.retries == 0
        and record.output_length < SHALLOW_OUTPUT_LENGTH_THRESHOLD
    )


def retry_bucket(retries: int) -> int:
    for bucket in HISTOGRAM_BUCKETS:
        if retries <= bucket:
            return bucket
    return HISTOGRAM_BUCKETS[-1]


def build_snapshot(
    records: Iterable[TaskRecord],
    today: Optional[date] = None,
) -> TaskDepthSnapshot:
    today = today or date.today()
    window_start = today - timedelta(days=SPARKLINE_DAYS - 1)

    durations: Dict[str, List[float]] = defaultdict(list)
    throughput: Dict[date, int] = defaultdict(int)
    histogram: Dict[int, int] = {bucket: 0 for bucket in HISTOGRAM_BUCKETS}
    shallow = 0
    total = 0

    for record in records:
        durations[record.task_type].append(record.duration_ms)
        if window_start <= record.finished_at <= today:
            throughput[record.finished_at] += 1
        if record.succeeded:
            total += 1
            if is_shallow_success(record):
                shallow += 1
        histogram[retry_bucket(record.retries)] += 1

    return TaskDepthSnapshot(
        per_task_type={
            task_type: duration_stats(values)
            for task_type, values in durations.items()
        },
        throughput_sparkline=[
            throughput[window_start + timedelta(days=offset)]
            for offset in range(SPARKLINE_DAYS)
        ],
        shallow_success_ratio=(shallow / total) if total else 0.0,
        shallow_success_count=shallow,
        retry_histogram=histogram,
    )


def render_task_depth(snapshot: TaskDepthSnapshot) -> str:
    lines = ["Task Depth"]
    for task_type, stats in sorted(snapshot.per_task_type.items()):
        lines.append(
            f"{task_type}: p50={stats.p50:.0f}ms p95={stats.p95:.0f}ms "
            f"p99={stats.p99:.0f}ms n={stats.count}"
        )
    lines.append("throughput(7d): " + "".join(str(v) for v in snapshot.throughput_sparkline))
    lines.append(
        f"shallow success: {snapshot.shallow_success_ratio:.1%} "
        f"({snapshot.shallow_success_count})"
    )
    lines.append(
        "retries: "
        + " ".join(f"{k}={v}" for k, v in sorted(snapshot.retry_histogram.items()))
    )
    return "\n".join(lines)


def task_depth_widget(render: Callable[[TaskDepthSnapshot], str] = render_task_depth) -> WidgetSpec:
    return WidgetSpec(
        key="task_depth",
        title="Task Depth",
        placement="next-to:success_rate",
        render=render,
    )


def register(registry: WidgetRegistry) -> None:
    registry.register(task_depth_widget())
```