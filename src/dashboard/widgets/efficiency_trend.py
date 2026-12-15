from __future__ import annotations

"""Efficiency Trend dashboard widget.

Replaces the legacy single-number success-rate tile with a 14-day sparkline
series for four efficiency metrics, a delta badge comparing the trailing
7-day window against the prior 7-day window, and a per-task-type breakdown
sorted by token cost.

CLI-only rendering is available via:

    dashboard --widget efficiency_trend

A second, longer-horizon view renders three stacked series over 30 days
(tasks/day, degraded_rate %, kb_hit_rate %) plus a derived cost_per_task
line, with a right-hand anomaly rail and optional CSV export:

    dashboard --widget efficiency_trend_30d --export csv
"""

import argparse
import csv
import shutil
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable, Iterable, Mapping, Protocol, Sequence

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

WINDOW_DAYS = 14
DELTA_WINDOW_DAYS = 7
WIDGET_NAME = "efficiency_trend"

TREND_WINDOW_DAYS = 30
TREND_WIDGET_NAME = "efficiency_trend_30d"
ANOMALY_RISE_THRESHOLD = 0.25

SPARK_RAMP = "▁▂▃▄▅▆▇█"
SPARK_GAP = "·"

ANOMALY_MARK = "!"
RAIL_WIDTH = 3

# ---------------------------------------------------------------------------
# Metric formatting helpers
# ---------------------------------------------------------------------------

def _fmt_pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def _fmt_tokens(value: float) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return f"{value:.0f}"


def _fmt_latency(value: float) -> str:
    if value >= 1_000:
        return f"{value / 1_000:.2f}s"
    return f"{value:.0f}ms"


def _fmt_rate(value: float) -> str:
    return f"{value:.1f}/day"


def _fmt_cost(value: float) -> str:
    return f"${value:.4f}"


# ---------------------------------------------------------------------------
# Metric spec
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class MetricSpec:
    key: str
    label: str
    fmt: Callable[[float], str]
    higher_is_better: bool
    delta_mode: str  # "pct" or "pp"


METRICS: tuple[MetricSpec, ...] = (
    MetricSpec(
        key="verified_success_rate",
        label="Verified success",
        fmt=_fmt_pct,
        higher_is_better=True,
        delta_mode="pp",
    ),
)

# ---------------------------------------------------------------------------
# 30-day stacked trend series
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TrendSeries:
    key: str
    label: str
    fmt: Callable[[float], str]
    stacked: bool


TREND_SERIES: tuple[TrendSeries, ...] = (
    TrendSeries("tasks_per_day", "Tasks/day", _fmt_rate, stacked=True),
    TrendSeries("degraded_rate", "Degraded rate", _fmt_pct, stacked=True),
    TrendSeries("kb_hit_rate", "KB hit rate", _fmt_pct, stacked=True),
)

COST_PER_TASK_KEY = "cost_per_task"


@dataclass(frozen=True)
class DayRecord:
    day: date
    tasks: int
    degraded_rate: float
    kb_hit_rate: float
    token_spend: float
    wall_time_s: float


@dataclass(frozen=True)
class Anomaly:
    day: date
    tasks_rise: float
    cost_rise: float


def cost_per_task(record: DayRecord) -> float:
    """Derived line: token spend normalised by wall time and task volume."""
    if record.tasks <= 0:
        return 0.0
    return record.token_spend / (record.wall_time_s * record.tasks)


def _pct_rise(previous: float, current: float) -> float:
    if previous <= 0:
        return 0.0 if current <= 0 else 1.0
    return (current - previous) / previous


def detect_anomalies(records: Sequence[DayRecord]) -> list[Anomaly]:
    """Flag days where tasks/day rises >25% while cost_per_task also rises."""
    anomalies: list[Anomaly] = []
    for previous, current in zip(records, records[1:]):
        tasks_rise = _pct_rise(float(previous.tasks), float(current.tasks))
        cost_rise = _pct_rise(cost_per_task(previous), cost_per_task(current))
        if tasks_rise > ANOMALY_RISE_THRESHOLD and cost_rise > 0:
            anomalies.append(
                Anomaly(day=current.day, tasks_rise=tasks_rise, cost_rise=cost_rise)
            )
    return anomalies


def _stacked_bars(values: Sequence[float], width: int) -> list[str]:
    total = sum(values) or 1.0
    lines: list[str] = []
    for column in range(width):
        stack = ""
        for value in values:
            height = max(0, int(round(value / total * len(SPARK_RAMP))))
            stack += SPARK_RAMP[min(height, len(SPARK_RAMP) - 1)]
        lines.append(stack or SPARK_GAP)
    return lines


def render_trend_widget(
    records: Sequence[DayRecord],
    terminal_width: int | None = None,
) -> str:
    """Render the 30-day stacked trend with the anomaly rail on the right."""
    width = terminal_width or shutil.get_terminal_size((100, 24)).columns
    anomalies = {a.day: a for a in detect_anomalies(records)}
    plot_width = min(TREND_WINDOW_DAYS, max(20, width - RAIL_WIDTH - 24))

    rows = [f"Efficiency trend — last {TREND_WINDOW_DAYS} days"]
    for series in TREND_SERIES:
        values = [getattr(record, series.key) for record in records]
        rows.append(
            f"  {series.label:<14}"
            + "".join(_stacked_bars(values, plot_width))
            + f"  {series.fmt(values[-1])}"
        )

    costs = [cost_per_task(record) for record in records]
   