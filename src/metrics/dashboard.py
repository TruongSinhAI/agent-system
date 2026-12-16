#!/usr/bin/env python3
"""
metrics — dashboard widget for task-run telemetry.

Renders four panels:
  1. Latency p50/p95/p99 per task_type, with a sparkline of the p95 trend.
  2. token_cost and estimated $ per day, with a 7-day trend.
  3. retry_count histogram.
  4. "Silent failure" panel: tasks that exited 0 but produced empty output,
     sub-threshold output length, or triggered a validator warning.

Usage:
  metrics [--source PATH] [--window DAYS] [--min-bytes N] [--json]
  metrics --panel task-health [--source PATH] [--window DAYS]
  metrics dashboard [--source PATH] [--window DAYS] [--json]
  metrics dashboard --html out.html [--source PATH] [--window DAYS]
  metrics report --daily [--source PATH] [--knowledge PATH] [--html]
  metrics report --daily --stale-knowledge [--archive-days N]
  metrics report --since 7d [--source PATH] [--json]

`--json` emits a single machine-readable object on stdout for piping:
  metrics --json | jq '.panels.silent_failures[].task_id'

The same four signals are exposed as the `TaskHealthPanel` dashboard widget:
  system dashboard --panel task-health

`metrics dashboard` is the widget set that reports what a binary success rate
hides: p50/p95 duration per task_type, token cost per task_type, retry-count
distribution, tool-call fan-out, and a 7-day sparkline of each. A
"regression flags" row turns amber when p95 duration or token cost rises more
than 25% over the trailing 7-day mean, even when success rate stays at 100%.

`metrics report --daily` renders the human-readable daily summary — tasks
executed, success rate, p50/p95 duration, tool-call count per task, and
knowledge entries added/promoted today — each with a 7-day sparkline, and
persists the snapshot to metrics/history/YYYY-MM-DD.json so trends stay
queryable. `--stale-knowledge` appends a section listing entries with
hit_count == 0 for 30+ days, flagged for archival.

`MetricsDashboard` is the object-oriented surface for the same widget set. It
renders four panels beyond the success-rate line:
  1. latency p50/p95 per task_type
  2. token cost per task_type and daily spend
  3. retry/attempt-count distribution
  4. a "silent failure" detector flagging tasks marked SUCCESS that ran
     > 3x p95 for their task_type, made zero tool calls on a task_type that
     normally uses tools, or produced empty output
It is exposed both as `metrics dashboard --window 7d` and as a `GET /metrics`
JSON endpoint (see `serve_metrics`).

`render_dashboard()` is the terminal/HTML daily dashboard: throughput
sparkline (tasks/hour over 24h), p50/p95 duration and token cost per
task_type, retry-and-recovery rate, and knowledge-base growth. Because the
binary success rate is saturated at 100.0%, the headline metric is
*first-attempt success rate* (tasks with retry_count == 0 / total) and
*cost per successful task*.

Four-panel widget (`TaskHealthPanel`, `metrics report --since 7d`)
-------------------------------------------------------------------
The single success-rate headline is replaced by a four-panel view, because a
binary success rate is saturated at 100.0% and therefore carries no signal:

  panel 1  success rate          (kept, demoted from headline to one panel)
  panel 2  latency percentiles   p50/p95/p99 per task_type
  panel 3  token / cost          tokens per task and daily spend total
  panel 4  volume                7-day sparkline of tasks per day

Every panel is rendered by `render_four_panel()` and is reachable two ways:
`metrics dashboard --panel task-health` (widget) and `metrics report --since
7d` (text). `--since` accepts `Nd`, `Nh`, or `Nw` and defaults to `7d`; the
same window is used by both entry points so the widget and the CLI never
disagree.

Saturation & Latency widget (`SaturationLatencyWidget`)
-------------------------------------------------------
Success rate is pinned at 100.0% in this repo, so a success-rate headline is
pure decoration. The `Saturation & Latency` widget drops it entirely and
replaces it with four metrics that still move when the system degrades:

  cell (0,0)  latency          p50/p95/p99 task duration, per task_type and
                               overall, with a 7-day sparkline of p95
  cell (0,1)  task mix         histogram of tasks by intent/tool, with a
                               7-day sparkline of the dominant intent share
  cell (1,0)  retry-and-recover  tasks that succeeded only after an internal
                               retry or a fallback path, with a 7-day sparkline
  cell (1,1)  near-miss        tasks where a tool returned a non-fatal error
                               or an empty result, or the agent needed more
                               than `--near-miss-steps` steps, with a sparkline

The four cells are laid out as a 2x2 grid by `render_saturation_grid()`, and
each cell carries its own trailing-7-day sparkline so a cell can be read as
"now vs. last week" without opening a second view. The widget is reachable as
`metrics dashboard --panel saturation-latency`, as
`SaturationLatencyWidget().render()`, and as the `saturation_latency` key of
the `--json` payload.

Telemetry backing store (`src/metrics/collector.py`)
----------------------------------------------------
Panels are backed by `MetricsCollector`, which appends one row per task to
`data/metrics/timeseries.db` (SQLite, WAL mode) recording `duration_ms`,
`tokens_in`, `tokens_out`, and `cost_usd`, plus task_type, exit_code, retry
count and output_bytes for the panels that need them. `MetricsCollector` is
the in-repo mirror of `src/metrics/collector.py`; `record()` is called on
every task completion, and `rows()` is the single read path used by all four
panels. When no database exists yet the collector falls back to the JSON
`--source` file so the widget still renders.

`SaturationLatencyWidget` reads the same `rows()` path. Retry-and-recover is
derived from `retry_count > 0` on a row whose `exit_code == 0`; near-miss is
derived from `nonfatal_errors > 0`, `output_bytes == 0`, or
`steps > near_miss_steps`. All four cells share one window (`--window`,
default 7d) so the grid never mixes horizons.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

SPARK_RAMP = " .:-=+*#%@"
CURRENCY = os.environ.get


# --------------------------------------------------------------------------
# Saturation & Latency widget
# --------------------------------------------------------------------------

SATURATION_CELLS: Tuple[Tuple[int, int, str], ...] = (
    (0, 0, "latency"),
    (0, 1, "task_mix"),