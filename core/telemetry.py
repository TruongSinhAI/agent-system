"""Metrics layer for task execution telemetry.

Records one JSON line per task to ``metrics/tasks.jsonl`` and maintains a
rolling daily summary at ``metrics/summary_<date>.json`` containing p50/p95
duration, mean tokens, mean cost, mean self_score, retry rate and a
per-task-type breakdown.  ``report(window='7d')`` prints a today-vs-prior-
window comparison table and flags any metric that regressed by more than 20%.

``dashboard(window='7d')`` (CLI: ``system metrics --dashboard``) renders a
7-day trend of p50/p95 latency, cost per task and mean self_score, and flags
any task type whose p95 latency exceeds 2x its median.

Silent failures are detected by :func:`detect_silent_failure` (normally via
:func:`wrap_task`): a task that reports success but produced an empty or
truncated output, ran in under 1% of its task type's p50 duration, or emitted
zero tool calls / zero output tokens is marked *suspect* rather than failed.
Suspects are appended to ``metrics/suspect.jsonl``, rendered by the
``suspects`` dashboard widget and excluded from the headline success rate
until they are reviewed.  ``system metrics --replay <task_id>`` re-runs one.
"""

from __future__ import annotations

import json
import math
import os
import statistics
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

METRICS_DIR = Path(os.environ.get("METRICS_DIR", "metrics"))
TASKS_FILE = METRICS_DIR / "tasks.jsonl"
SUSPECT_FILE = METRICS_DIR / "suspect.jsonl"
SUSPECT_REVIEW_FILE = METRICS_DIR / "suspect_reviewed.json"
SUMMARY_GLOB = "summary_*.json"

REGRESSION_THRESHOLD = 0.20  # >20% worse than the baseline is a regression

# A task type is flagged when its p95 latency is worse than this multiple of
# its own median latency.
P95_VS_MEDIAN_FLAG = 2.0

# Default window for both ``report`` and ``dashboard``.
DEFAULT_WINDOW = "7d"

# Used to derive cost when a caller does not supply ``cost_usd``.
COST_PER_1K_TOKENS = float(os.environ.get("METRICS_COST_PER_1K_TOKENS", "0.0"))

# --------------------------------------------------------------------------
# Silent-failure detection
# --------------------------------------------------------------------------
# A task is *suspect* (never "failed") when it reports success but one of the
# heuristics below trips.  Suspects are logged to ``suspect.jsonl``, shown in
# the dashboard widget and excluded from the headline success rate until
# someone reviews them.
SUSPECT_MIN_OUTPUT_CHARS = int(os.environ.get("METRICS_SUSPECT_MIN_OUTPUT_CHARS", "16"))
SUSPECT_MIN_DURATION_RATIO = 0.01  # <1% of the task type's p50 duration
SUSPECT_MIN_TOOL_CALLS = 1
SUSPECT_MIN_OUTPUT_TOKENS = 1

# Per-task-type overrides; any key may be absent and falls back to the
# module-level defaults above.
SUSPECT_THRESHOLDS: Dict[str, Dict[str, float]] = {
    "chat": {"min_output_chars": 8},
    "extract": {"min_output_chars": 64, "min_tool_calls": 1},
    "refactor": {"min_output_chars": 128, "min_tool_calls": 2},
    "search": {"min_output_chars": 32