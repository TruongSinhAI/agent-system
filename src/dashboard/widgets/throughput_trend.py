```python
#!/usr/bin/env python3
"""
dashboard.py -- knowledge-base dashboard widget.

Renders a 30-day sparkline of tasks/day with overlaid p50/p95 task latency,
plus a KB-growth line (entries added vs. retired).  Also computes a
'knowledge velocity' KPI (new_entries / total_tasks) and raises a red flag
when velocity < 0.01 for 7 consecutive days.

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

SPARK_RAMP = " .:-=+*#%@"  # low -> high density glyphs
BAR_GLYPH = "#"            # near_miss bar strip glyph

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

WIDGET_CONFIG_YAML = """\
[widgets]

[widgets.throughput_trend]
renderer = throughput_trend
window = 14d
refresh = 5m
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
        return self