from __future__ import annotations

"""Task outcome tracking, metrics aggregation and dashboard reporting.

Replaces the previous binary success boolean with a four-state outcome enum
and records per-task duration_ms, token_in/token_out, tool_call_count,
retry_count and cost.  Every task is appended to a daily metrics log at
``metrics/daily.jsonl`` which is then aggregated into

    (success_rate, (p50_duration_ms, p95_duration_ms), retry_rate, degraded_rate)

instead of the old single 'Success rate: 100.0%' float.

The ``dashboard`` CLI command renders that data twice: a fixed-width terminal
table and a self-contained HTML widget with four panels:

    1. tasks/day trend
    2. p50/p95 latency by task_type
    3. token cost per task_type
    4. knowledge base growth curve

A second metrics layer persists one file per calendar day,
``metrics/day-YYYY-MM-DD.jsonl``, carrying duration_ms, tool_calls_count,
token_in/token_out, retry_count and a 1-5 self-assessed quality score.  It is
surfaced by ``metrics report [--days 7]`` and by the ``SuccessVsEfficiency``
dashboard widget, which plots task volume against median duration and mean
tool_calls per task and flags outliers above 2x the 30-day median duration.
"""

import argparse
import json
import os
import sys
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from html import escape
from pathlib import Path
from typing import Iterable, Sequence

METRICS_DIR = Path("metrics")
DAILY_JSONL = METRICS_DIR / "daily.jsonl"
DASHBOARD_HTML = METRICS_DIR / "dashboard.html"

QUALITY_SCORE_MIN = 1
QUALITY_SCORE_MAX = 5
OUTLIER_MULTIPLIER = 2.0
OUTLIER_WINDOW_DAYS = 30


class Outcome(Enum):
    """Four-state task outcome."""

    SUCCESS = "success"
    SUCCESS_WITH_RETRY = "success_with_retry"
    SUCCESS_DEGRADED = "success_degraded"  # fallback path, timeout retry or partial output
    FAILURE = "failure"

    @property
    def succeeded(self) -> bool:
        return self