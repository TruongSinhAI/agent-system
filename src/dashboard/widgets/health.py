```python
"""SystemHealthWidget — dashboard widget for the run-analytics report.

Panels
------
1. Throughput sparkline: tasks/day for the trailing 14 days.
2. Latency & cost: p50/p95 duration and token cost per top-5 ``task_type``.
3. Failure mix: soft-failure rate rendered as a series separate from hard failures.
4. Knowledge base: growth curve with reuse-hit-rate (``reused_runs / total_runs``).

The widget is UI-agnostic: it computes a single :class:`HealthSnapshot` and then
renders it either as panels (``render_panels``) or as a markdown table for
non-UI consumers (``render_markdown``), wired to the report command via
``--widget health``.
"""

from __future__ import annotations

import argparse
import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Iterable, Mapping, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

THROUGHPUT_WINDOW_DAYS = 14
TOP_TASK_TYPES = 5
SPARKLINE_FLOOR = "▁"
SPARKLINE_BLOCKS = "▁▂▃▄▅▆▇█"
PERCENTILE_LATENCY = (50, 95)


# --------------------------------------------------------------------------- #
# Snapshot model
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class TaskTypeStats:
    task_type: str
    runs: int
    p50_duration_s: float
    p95_duration_s: float
    p50_tokens: int
    p95_tokens: int


@dataclass(frozen=True)
class FailureSeries:
    """Soft and hard failures are deliberately kept as two independent series."""

    days: Sequence[date]
    soft_rates: Sequence[float]  # 0.0 - 1.0
    hard_rates: Sequence[float]  # 0.0 - 1.0

    @property
    def soft_mean(self) -> float:
        return _mean(self.soft_rates)

    @property
    def hard_mean(self) -> float:
        return _mean(self.hard_rates)


@dataclass(frozen=True)
class KbGrowthPoint:
    as_of: date
    entries: int
    total_runs: int
    reused_runs: int

    @property
    def reuse_hit_rate(self) -> float:
        if self.total_runs <= 0:
            return 0.0
        return self.reused_runs / self.total_runs


@dataclass(frozen=True)
class HealthSnapshot:
    window_end: date
    throughput_days: Sequence[date]
    throughput_per_day: Sequence[int]
    task_types: Sequence[TaskTypeStats]
    failures: FailureSeries
    kb_growth: Sequence[KbGrowthPoint]

    @property
    def total_runs_window(self) -> int:
        return sum(self.throughput_per_day)

    @property
    def kb_latest(self) -> KbGrowthPoint | None:
        return self.kb_growth[-1] if self.kb_growth else None


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def percentile(values: Sequence[float], q: float) -> float:
    """Nearest-rank percentile, safe on empty input."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = math.ceil((q / 100.0) * len(ordered))
    return float(ordered[max(0, min(rank, len(ordered)) - 1)])


def sparkline(values: Sequence[int], width: int = THROUGHPUT_WINDOW_DAYS) -> str:
    """Render values as a unicode block sparkline, normalised across the window."""
    if not values:
        return SPARKLINE_FLOOR * width
    lo, hi = min(values), max(values)
    span = hi - lo
    if span == 0:
        return SPARKLINE_BLOCKS[len(SPARKLINE_BLOCKS) // 2] * len(values)
    out = []
    for v in values:
        idx = int(((v - lo) / span) * (len(SPARKLINE_BLOCKS) - 1) + 0.5)
        out.append(SPARKLINE_BLOCKS[idx])
    return "".join(out)


def _fmt_pct(rate: float) -> str:
    return f"{rate * 100:.1f}%"


def _fmt_int(n: float) -> str:
    return f"{int(round(n)):,}"


# --------------------------------------------------------------------------- #
# Widget
# --------------------------------------------------------------------------- #


class SystemHealthWidget:
    """Four-panel system health widget.

    ``data`` is expected to be a mapping with the keys consumed by
    :meth:`build_snapshot`; it is intentionally duck-typed so the widget can be
    fed by a live store in the UI and by a fixture in tests.
    """

    def __init__(self, data: Mapping, *, window_days: int = THROUGHPUT_WINDOW_DAYS):
        self.data = data
        self.window_days = window_days

    # -- snapshot ---------------------------------------------------------- #

    def build_snapshot(self) -> HealthSnapshot:
        window_end = self.data.get("window_end") or date.today()
        days = [window_end - timedelta(days=i) for i in range(self.window_days - 1, -1, -1)]
        per_day_map = self.data.get("tasks_per_day", {})
        throughput = [int(per_day_map.get(d, 0)) for d in days]

        task_types = self._task_type_stats(self.data.get("task_type_rows", []))
        failures = self._failure_series(days, self.data.get("failure_rows", []))
        kb_growth = self._kb_growth(self.data.get("kb_rows", []))

        return HealthSnapshot(
            window_end=window_end,
            throughput_days=days,
            throughput_per_day=throughput,
            task_types=task_types,
            failures=failures,
            kb_growth=kb_growth,
        )

    def _task_type_stats(self, rows: Iterable[Mapping]) -> list[TaskTypeStats]:
        grouped: dict[str, list[Mapping]] = {}
        for row in rows:
            grouped.setdefault(str(row["task_type"]), []).append(row)

        stats = []
        for task_type, group in grouped.items():
            durations = [float(r["duration_s"]) for r in group]
            tokens = [int(r["tokens"]) for r in group]
            stats.append(
                TaskTypeStats(
                    task_type=task_type,
                    runs=len(group),
                    p50_duration_s=percentile(durations, PERCENTILE_LATENCY[0]),
                    p95_duration_s=percentile(durations, PERCENTILE_LATENCY[1]),
                    p50_tokens=int(percentile(tokens, PERCENTILE_LATENCY[0])),
                    p95_tokens=int(percentile(tokens, PERCENTILE_LATENCY[1])),
                )
            )
        stats.sort(key=lambda s: s.runs, reverse=True)
        return stats[:TOP_TASK_TYPES]

    def _failure_series(
        self, days: Sequence[date], rows: Iterable[Mapping]
    ) -> FailureSeries:
        by_day: dict[date, dict[str, int]] = {
            d: {"runs": 0, "soft": 0, "hard": 0} for d in days
        }
        for row in rows:
            bucket = by_day.setdefault(row["day"], {"runs": 0, "soft": 0, "hard": 0})
            bucket["runs"] += int(row.get("runs", 0))
            bucket["soft"] += int(row.get("soft", 0))
            bucket["hard"] += int(row.get("hard", 