#!/usr/bin/env python3
"""
dashboard.py -- knowledge-base dashboard widget.

Renders a 30-day sparkline of tasks/day with overlaid p50/p95 task latency,
plus a KB-growth line (entries added vs. retired).  Also computes a
'knowledge velocity' KPI (new_entries / total_tasks) and raises a red flag
when velocity < 0.01 for 7 consecutive days.

Adds the 'Learning Curve' widget (verified_rate trend, p50/p95 duration,
estimated cost per task, top task types by volume, KB growth with hit-rate)
and the `report digest --daily` command that renders the same figures as an
ASCII digest, including a 'repeated work' section for automation candidates.

Rendering targets:
  * CLI  -> ASCII  (python dashboard.py --dashboard)
  * Web  -> SVG    (render_svg(), or serve via --serve)
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

WINDOW_DAYS = 30          # sparkline window
VELOCITY_THRESHOLD = 0.01  # red-flag threshold
VELOCITY_RUN_DAYS = 7      # consecutive days required to trip the flag

TREND_WINDOW_DAYS = 14     # throughput_trend widget window
TREND_WEEK_DAYS = 7        # trailing mean / "this week" window

LEARNING_CURVE_WINDOW_DAYS = 30   # learning_curve widget window
VERIFIED_TREND_DAYS = 14          # verified_rate trend window
TOP_TASK_TYPES = 5                # top-N task types by volume
REPEATED_WORK_MIN = 5             # occurrences before a signature is "repeated"
ESTIMATED_COST_PER_TASK = 0.042   # USD, fallback when no cost is recorded

SPARK_RAMP = " .:-=+*#%@"  # low -> high density glyphs
BAR_GLYPH = "#"            # near_miss bar strip glyph
TREND_GLYPHS = ("+", "-", "=")

# --------------------------------------------------------------------------
# Widget registration (dashboard/config.yaml)
# --------------------------------------------------------------------------
#
# [widgets]
# [widgets.throughput_trend]
# renderer  = throughput_trend
# window    = 14d
# refresh   = 5m
#
# [widgets.learning_curve]
# renderer  = learning_curve
# window    = 30d
# refresh   = 15m
# metrics   = verified_rate,p50,p95,cost_per_task,top_task_types,kb_growth,hit_rate
#

WIDGET_CONFIG_YAML = """\
[widgets]

[widgets.throughput_trend]
renderer = throughput_trend
window = 14d
refresh = 5m

[widgets.learning_curve]
renderer = learning_curve
window = 30d
refresh = 15m
metrics = verified_rate,p50,p95,cost_per_task,top_task_types,kb_growth,hit_rate
"""

# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass
class DayStat:
    """Aggregate statistics for a single calendar day."""

    day: date
    tasks: int = 0
    latencies_ms: List[float] = field(default_factory=list)
    entries_added: int = 0
    entries_retired: int = 0
    verified: int = 0
    kb_hits: int = 0
    kb_lookups: int = 0
    cost_usd: float = 0.0
    near_miss_count: int = 0

    # -- derived ---------------------------------------------------------
    @property
    def p50(self) -> float:
        return _percentile(self.latencies_ms, 50)

    @property
    def p95(self) -> float:
        return _percentile(self.latencies_ms, 95)

    @property
    def net_growth(self) -> int:
        return self.entries_added - self.entries_retired

    @property
    def verified_rate(self) -> float:
        if not self.tasks:
            return 0.0
        return self.verified / self.tasks

    @property
    def hit_rate(self) -> float:
        if not self.kb_lookups:
            return 0.0
        return self.kb_hits / self.kb_lookups

    @property
    def cost_per_task(self) -> float:
        if not self.tasks:
            return 0.0
        return self.cost_usd / self.tasks


@dataclass
class TaskTypeStat:
    """Volume/cost roll-up for one task type."""

    task_type: str
    count: int = 0
    verified: int = 0
    cost_usd: float = 0.0
    total_latency_ms: float = 0.0

    @property
    def share(self) -> float:
        return self.count

    @property
    def verified_rate(self) -> float:
        if not self.count:
            return 0.0
        return self.verified / self.count

    @property
    def mean_latency_ms(self) -> float:
        if not self.count:
            return 0.0
        return self.total_latency_ms / self.count


@dataclass
class RepeatedWork:
    """A task signature seen often enough to be an automation candidate."""

    signature: str
    occurrences: int
    cached: bool
    task_type: str = ""
    total_latency_ms: float = 0.0
    total_cost_usd: float = 0.0

    @property
    def mean_latency_ms(self) -> float:
        if not self.occurrences:
            return 0.0
        return self.total_latency_ms / self.occurrences

    @property
    def estimated_savings_usd(self) -> float:
        # an automatable sequence is assumed to cost ~15% of a manual run
        return self.occurrences * ESTIMATED_COST_PER_TASK * 0.85

    @property
    def label(self) -> str:
        if self.cached:
            return "cached"
        return "AUTOMATE"


@dataclass
class Digest:
    """Everything the daily digest renders."""

   