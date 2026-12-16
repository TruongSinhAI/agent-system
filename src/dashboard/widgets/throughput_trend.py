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

Adds the 'throughput_trend' widget: a 30-day dual-axis sparkline (bars for
tasks/day on the left axis, a line for kb_entry_count on the right axis) with
a 'tasks per KB entry' ratio readout and the top-5 recurring task_signatures
by use_count.  Reachable via `dashboard --widget throughput_trend` and embedded
in the daily summary email.

Adds the 'combined_trend' widget: a 30-day dual-axis chart of tasks/day
(left axis, bars) overlaid with KB entry growth (right axis, line) and
avg tokens/task (right axis, dotted line), plus a right-hand panel listing
the top 5 task signatures by volume, each with a 'promote to playbook'
button.  Metrics are polled from the metrics store every 60s and rendered
output is cached for 30s.  Reachable via
`dashboard --widget combined_trend`.

Adds the 'throughput_cost_trend' widget: a 30-day sparkline of tasks/day with
p50 and p95 duration per task type and estimated cost per task
(tokens * unit price).  Adds the 'kb_coverage' widget: the percentage of
today's tasks that matched a knowledge base entry, plus the total entry count.
Both read from data/metrics.jsonl and are registered in src/dashboard/layout.py
under a new 'Trends' tab.

Rendering targets:
  * CLI  -> ASCII  (python dashboard.py --dashboard)
  * Web  -> SVG    (render_svg(), or serve via --serve)
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

WINDOW_DAYS = 30          # sparkline window
VELOCITY_THRESHOLD = 0.01  # red-flag threshold
VELOCITY_RUN_DAYS = 7      # consecutive days required to trip the flag

TREND_WINDOW_DAYS = 14     # throughput_trend widget window
TREND_WEEK_DAYS = 7        # trailing mean / "this week" window

THROUGHPUT_WINDOW_DAYS = 30      # dual-axis sparkline window
THROUGHPUT_TOP_SIGNATURES = 5    # top-N recurring task_signatures
THROUGHPUT_PLOT_HEIGHT = 9       # rows in the dual-axis plot
THROUGHPUT_PLOT_WIDTH = 60       # columns in the dual-axis plot
BAR_GLYPH = "#"                  # tasks/day bar strip glyph
LINE_GLYPH = "*"                 # kb_entry_count line glyph
DUAL_GLYPH = "%"                 # bar + line overlap

COMBINED_TREND_WINDOW_DAYS = 30   # combined_trend widget window
COMBINED_TOP_SIGNATURES = 5       # top-N task signatures in side panel
COMBINED_PLOT_HEIGHT = 11         # rows in the combined dual-axis chart
COMBINED_PLOT_WIDTH = 64          # columns in the combined dual-axis chart
TASKS_BAR_GLYPH = "#"             # tasks/day bars (left axis)
KB_GROWTH_GLYPH = "+"             # kb_entry_count line (right axis)
TOKENS_LINE_GLYPH = "."           # avg tokens/task line (right axis)
COMBINED_OVERLAP_GLYPH = "@"      # tasks/day bar + KB growth line overlap
PANEL_WIDTH = 34                  # columns of the right-hand signature panel
PROMOTE_BUTTON_LABEL = "promote to playbook"
METRICS_POLL_SECONDS = 60         # metrics store poll interval
RENDER_CACHE_SECONDS = 30         # rendered-output cache TTL

LEARNING_CURVE_WINDOW_DAYS = 30   # learning_curve widget window
VERIFIED_TREND_DAYS = 14          # verified_rate trend window
TOP_TASK_TYPES = 5                # top-N task types by volume
REPEATED_WORK_MIN = 5             # occurrences before a signature is "repeated"
ESTIMATED_COST_PER_TASK = 0.042   # USD, fallback when no cost is recorded

SPARK_RAMP_GLYPHS = " .:-=+*#@"   # low -> high density sparkline ramp
SPARK_MIN_COLS = 20               # minimum sparkline width
SPARK_MAX_COLS = 72               # maximum sparkline width

# --- 'Throughput & Cost Trend' widget -------------------------------------

THROUGHPUT_COST_WINDOW_DAYS = 30      # sparkline window for tasks/day + cost
THROUGHPUT_COST_PLOT_HEIGHT = 10      # rows in the throughput/cost plot
THROUGHPUT_COST_PLOT_WIDTH = 60       # columns in the throughput/cost plot
THROUGHPUT_COST_BAR_GLYPH = "#"       # tasks/day bar glyph
COST_LINE_GLYPH = "$"                 # estimated cost/task line glyph
COST_OVERLAP_GLYPH = "&"              # bar + cost line overlap
COST_PER_TOKEN = 0.000002             # USD per token (unit price, fallback)
COST_DECIMALS = 4                     # USD precision in the cost readout
DURATION_DECIMALS = 1                 # seconds precision for p50/p95
TOP_COST_TASK_TYPES = 5               # task types listed with p50/p95/cost

# --- 'KB Coverage' widget --------------------------------------------------

KB_COVERAGE_WINDOW_DAYS = 14          # trailing coverage trend window
KB_COVERAGE_TARGET = 0.60             # coverage target used for the flag
KB_COVERAGE_PLOT_HEIGHT = 6           # rows in the coverage bar strip
KB_COVERAGE_BAR_GLYPH = "="           # coverage bar glyph
KB_COVERAGE_TARGET_GLYPH = "|"        # target marker glyph
KB_COVERAGE_LOW_GLYPH = "!"           # shown when coverage < target

# --- data source + layout registration ------------------------------------

METRICS_PATH = Path(os.environ.get("KB_METRICS_PATH", "data/metrics.jsonl"))
L