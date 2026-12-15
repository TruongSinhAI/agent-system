from __future__ import annotations

"""Efficiency Trend dashboard widget.

Replaces the legacy single-number success-rate tile with a 14-day sparkline
series for four efficiency metrics, a delta badge comparing the trailing
7-day window against the prior 7-day window, and a per-task-type breakdown
sorted by token cost.

CLI-only rendering is available via:

    dashboard --widget efficiency_trend
"""

import argparse
import shutil
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable, Iterable, Mapping, Protocol, Sequence

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

WINDOW_DAYS = 14
DELTA_WINDOW_DAYS = 7
WIDGET_NAME = "efficiency_trend"

SPARK_RAMP = "▁▂▃▄▅▆▇█"
SPARK_GAP = "·"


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
        delta_mode