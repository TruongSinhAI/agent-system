#!/usr/bin/env python3
"""kb — knowledge-base CLI with a baseline-drift monitor.

The drift monitor keeps rolling 7-day means for the four core health metrics

    * p50 latency (ms)
    * p95 latency (ms)
    * tokens / task
    * tool-call count / task

in ``telemetry/baselines.json`` and compares *today's* value against that
baseline.  A metric that is more than 25% above its baseline produces a
**warning** (printed to stderr and recorded in the baseline file) — it never
fails the run, so ``kb doctor --drift`` exits 0 in the presence of drift.

Usage
-----
    kb doctor --drift            # print current vs. baseline table + top-3 token growth
    kb doctor --drift --json     # machine readable output
    kb doctor --drift --update   # recompute and persist the rolling baselines first
    kb baseline update           # same as --update, without the table

Telemetry is read from ``telemetry/events.jsonl`` (one JSON object per line):

    {"ts": "2024-05-01T09:14:02Z", "task": "ingest", "latency_ms": 812.4,
     "tokens": 4310, "tool_calls": 7}
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #

BASELINE_FILE = Path(os.environ.get("KB_BASELINES", "telemetry/baselines.json"))
EVENT_FILE = Path(os.environ.get("KB_EVENTS", "telemetry/events.jsonl"))

WINDOW_DAYS = 7          # rolling mean window
DRIFT_THRESHOLD = 0.25   # 25% above baseline -> warning
TOP_N_GROWTH = 3         # tasks flagged by token growth
SCHEMA_VERSION = 1

METRICS: Tuple[str, ...] = (
    "p50_latency_ms",
    "p95_latency_ms",
    "tokens_per_task",
    "tool_calls_per_task",
)

METRIC_LABELS = {
    "p50_latency_ms": "p50 latency (ms)",
    "p95_latency_ms": "p95 latency (ms)",
    "tokens_per_task": "tokens/task",
    "tool_calls_per_task": "tool calls/task",
}

UNITS = {
    "p50_latency_ms": "ms",
    "p95_latency_ms": "ms",
    "tokens_per_task": "tok",
    "tool_calls_per_task": "calls",
}


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def parse_ts(raw: str) -> datetime:
    """Parse an ISO-8601 timestamp, tolerating a trailing 'Z' and missing tz."""
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%