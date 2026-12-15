from __future__ import annotations

"""Task statistics CLI.

Usage:
    python -m cli.task_stats [--window 7d|30d] [--by tag] [--json] [--csv PATH] [--watch]

Reports:
    1. Throughput (per hour / per day) with trend vs. the immediately prior window.
    2. quality_score distribution (p10 / p50 / p90) -- not just a success rate.
    3. Per-task-type and per-tag breakdown: volume, latency p95, quality.
    4. `needs_review` queue depth and the top 5 failing verification checks.
    5. Knowledge base growth curve and the top 10 most-used entries.
    6. Token / cost consumed per verified task.
"""

import argparse
import csv
import json
import math
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

REFRESH_SECONDS = 5.0
DEFAULT_WINDOW = "7d"
DEFAULT_GROUP_BY = "type"
CSV_DEFAULT_PATH = "task_stats.csv"

_DURATION_UNITS = {
    "m": timedelta(minutes=1),
    "h": timedelta(hours=1),
    "d": timedelta(days=1),
    "w": timedelta(weeks=1),
}


# --------------------------------------------------------------------------- #
# Small numeric / formatting helpers
# --------------------------------------------------------------------------- #
def parse_window(spec: str) -> timedelta:
    """Parse `7d`, `30d`, `12h`, `2w`, `45m` into a timedelta."""
    text = (spec or "").strip().lower()
    if not text:
        raise argparse.ArgumentTypeError("window must not be empty")
    unit = text[-1]
    if unit not in _DURATION_UNITS:
        raise argparse.ArgumentTypeError(
            f"unknown window unit {unit!r}; use one of m, h, d, w (e.g. 7d)"
        )
    try:
        amount = int(text[:-1])
    except ValueError as exc:
        raise argparse