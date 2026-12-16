```python
#!/usr/bin/env python3
"""agent health — operational health report for the agent.

Usage:
    agent health [--window 24h|7d|30d] [--json] [--dashboard] [--config PATH]
    agent system health [--window 24h|7d|30d] [--json] [--config PATH]

Dashboard panels (red / amber / green):
    1. success rate        success vs. failure vs. silent failure
    2. latency by type     p50 / p95 latency per task type
    3. cost & burn         tokens + cost per task, daily burn rate
    4. retry & rework      retries and rework loops per task type

`system health` (subcommand of `system`, also reachable as `agent health`)
reads logs/near_misses.jsonl, telemetry blocks and task records over the
requested --window and prints a table with: tasks/day trend, success rate,
p50/p95 duration per top-5 task types, retry rate, near-miss rate with a
breakdown by trigger reason, knowledge base growth (entries added/week) and
a 'blind spots' section listing task types with < 10 samples.  Exit code 1
if the near-miss rate > 15% or any task type p95 exceeds 2x its baseline.

HTTP:
    GET /api/health?window=24h|7d|30d  -> JSON report from the trace store

Exit code 1 if any panel breaches its red threshold.
Wired into the scheduler as a daily digest.

Thresholds live in config/health.yaml (amber at p95 > 2x trailing 7d median).
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

WINDOW_RE = re.compile(r"^(\d+)([dhw])$") if False else None  # placeholder, see below

import re  # noqa: E402  (kept after placeholder to avoid shadowing)

_WINDOW_UNITS = {"d": 1, "w": 7, "h": 1 / 24}

DEFAULT_WINDOW = "7d"
STALE_AFTER_DAYS = 30
RISK_TOP_N = 5

API_PATH = "/api/health"
ALLOWED_WINDOWS = ("24h", "7d", "30d")

NEAR_MISS_FILE = "logs/near_misses.jsonl"
TELEMETRY_DIR = "telemetry"
TASK_RECORD_GLOB = "records/tasks"
KB_INDEX = "knowledge/index.jsonl"

NEAR_MISS_RATE_RED = 0.15
P95_BASELINE_MULTIPLE = 2.0
BLIND_SPOT_MIN_SAMPLES = 10

THRESHOLDS = {
    "min_tasks_per_day": 1.0,
    "min_success_rate": 0.85,
    "max_silent_failures": 3,
    "max_override_rate": 0.20,
    "min_knowledge_coverage": 0.60,
    "max_stale_ratio": 0.35,
    "max_uncovered_high_volume_tasks": 2,
}

# Red / amber / green bands. Amber at p95 > 2x the trailing 7d median.
DEFAULT_HEALTH_CONFIG: Dict[str, Any] = {
    "version": 1,
    "window_default": "7d",
    "trailing_median_window": "7d",
    "panels": {
        "success_rate": {
            "green": {"min_success_rate": 0.95},
            "amber": {"min_success_rate": 0.85, "max_silent_failure_rate": 0.05},
            "red": {"max_success_rate_below": 0.85, "min_silent_failure_rate": 0.10},
        },
        "latency_by_type": {
            "green": {"max_p95_over_trailing_median": 1.5},
            "amber": {"max_p95_over_trailing_median": 2.0},
            "red": {"min_p95_over_trailing_median": 2.0},
            "max_p50_s": 120.0,
        },
        "cost_burn": {
            "green": {"max_cost_per_task_usd": 0.05, "max_daily_burn_usd": 25.0},
            "amber": {"max_cost_per_task_usd": 0.15, "max_daily_burn_usd": 60.0},
            "red": {"min_cost_per_task_usd": 0.15, "min_daily_burn_usd": 60.0},
            "max_tokens_per_task": 24000,
        },
        "retry_rework": {
            "green": {"max_retry_rate": 0.05, "max_rework_per_task": 0.25},
            "amber": {"max_retry_rate": 0.15, "max_rework_per_task": 0.75},
            "red": {"min_retry_rate": 0.15, "min_rework_per_task": 0.75},
        },
    },
}

HEALTH_YAML = """# config/health.yaml — red / amber / green bands for `agent health`
version: 1
window_default: 7d
trailing_median_window: 7d
panels:
  success_rate:
    green:  { min_success_rate: 0.95 }
    amber:  { min_success_rate: 0.85, max_silent_failure_rate: 0.05 }
    red:    { max_success_rate_below: 0.85, min_silent_failure_rate: 0.10 }
  latency_by_type:
    green:  { max_p95_over_trailing_median: 1.5 }
    amber:  { max_p95_over_trailing_median: 2.0 }
    red:    { min_p95_over_trailing_median: 2.0 }
    max_p50_s: 120.0
  cost_burn:
    green:  { max_cost_per_task_usd: 0.05, max_daily_burn_usd: 25.0 }
    amber:  { max_cost_per_task_usd: 0.15, max_daily_burn_usd: 60.0 }
    red:    { min_cost_per_task_usd: 0.15, min_daily_burn_usd: 60.0 }
    max_tokens_per_task: 24000
  retry_rework:
    green:  { max_retry_rate: 0.05, max_rework_per_task: 0.25 }
    amber:  { max_retry_rate: 0.15, max_rework_per_task: 0.75 }
    red:    { min_retry_rate: 0.15, min_rework_per_task: 0.75 }
"""


# --------------------------------------------------------------------------
# Window helpers
# --------------------------------------------------------------------------


def window_days(window: str) -> float:
    """Return the length of *window* in days."""
    if window in ALLOWED_WINDOWS:
        return {"24h": 1.0, "7d": 7.0, "30d":