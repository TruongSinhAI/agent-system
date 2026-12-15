```python
#!/usr/bin/env python3
"""Structured telemetry for agent runs.

This module replaces the previous single aggregate success-rate counter with a
structured telemetry store:

* ``MetricsStore.record(event)``      -> append-only newline-delimited JSON in
                                        ``data/telemetry/events.jsonl``
* ``MetricsStore.rollup(daily=True)`` -> derived rollup in
                                        ``data/telemetry/daily.json``
* ``MetricsStore.slice_by(dim)``      -> in-memory grouping by any dimension
* ``metrics report --window 7d --by task_class`` -> CLI table with count,
  p50/p95 latency, median quality, retry rate and cost per task class.

Event schema (all records carry the same keys)::

    {
      "ts":            ISO-8601 UTC timestamp,
      "task_id":       str,
      "task_class":    str,
      "agent_type":    str,
      "model":         str,
      "duration_ms":   float,
      "tokens_in":     int,
      "tokens_out":    int,
      "steps":         int,
      "retries":       int,
      "tool_calls":    int,
      "outcome":       "success" | "failure" | "partial" | ...,
      "quality_score": float,
      "error_class":   str | null
    }

Per-task telemetry (added)::

* ``TaskTelemetryRecorder.record(...)`` -> append-only NDJSON in
  ``data/telemetry/tasks.ndjson`` with fields
  ``{ts, task_id, type, status, duration_ms, tokens_in, tokens_out,
     cost_usd, retries, tools[]}``
* ``metrics report [--window 7d]``      -> task count by type, p50/p95/p99
  duration, tokens and cost per task type, retry rate and tool-call fan-out.
* ``metrics dashboard``                 -> 7-day sparkline for volume, cost
  and latency.

No third-party dependencies.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import threading
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import (
    Any,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

__all__ = [
    "MetricsStore",
    "TaskTelemetryRecorder",
    "DEFAULT_ROOT",
    "EVENT_FIELDS",
    "TASK_FIELDS",
    "DIMENSIONS",
    "TASK_FILE",
    "parse_window",
    "estimate_cost",
    "percentile",
    "sparkline",
    "render_report",
    "render_dashboard",
    "main",
]

SCHEMA_VERSION = "1.0"

DEFAULT_ROOT = Path("data/telemetry")

EVENT_FIELDS: Tuple[str, ...] = (
    "ts",
    "task_id",
    "task_class",
    "agent_type",
    "model",
    "duration_ms",
    "tokens_in",
    "tokens_out",
    "steps",
    "retries",
    "tool_calls",
    "outcome",
    "quality_score",
    "error_class",
)

DIMENSIONS: Tuple[str, ...] = (
    "task_class",
    "agent_type",
    "model",
    "outcome",
    "error_class",
)

TASK_FIELDS: Tuple[str, ...] = (
    "ts",
    "task_id",
    "type",
    "status",
    "duration_ms",
    "tokens_in",
    "tokens_out",
    "cost_usd",
    "retries",
    "tools",
)

TASK_FILE = "tasks.ndjson"

_SPARK_RAMP = "▁▂▃▄▅▆▇█"

_WINDOW_RE = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$", re.IGNORECASE)

_UNIT_SECONDS = {
    "s": 1,
    "m": 60,
    "n": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_ts(value: str) -> datetime:
    """Parse an ISO-8601 timestamp, tolerating a trailing ``Z``."""
    text = (value or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return _utcnow()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_window(spec: str) -> timedelta:
    """Parse a window spec such as ``7d``, ``24h``, ``30m`` or ``90s``."""
    text = str(spec or "").strip()
    if not text:
        return timedelta(days=7)
    match = _WINDOW_RE.match(text)
    if not match:
        raise ValueError(f"unparseable window: {spec!r}")
    amount = int(match.group(1))
    unit = match.group(2).lower()
    return timedelta(seconds=amount * _UNIT_SECONDS[unit])


def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile over an already-numeric sequence."""
    data = sorted(float(v) for v in values)
    if not data:
        return 0.0
    if len(data) == 1:
        return data[0]
    pos = (len(data) - 1) * max(0.0, min(100.0, pct)) / 100.0
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return data[int(pos)]
    return data[low] + (data[high] - data[low]) * (pos - low)


def estimate_cost(
    tokens_in: int,
    tokens_out: int,
    price_in: float = 3.0e-6,
    price_out: float = 1.5e-5,
) -> float:
    """Approximate USD cost from token counts."""
    return round(max(0, tokens_in) * price_in + max(0, tokens_out) * price_out, 6)


def sparkline(values: Sequence[float], width: int = 40) -> str:
    """Render a unicode sparkline; flat series render as a mid ramp bar."""
    data = [float(v) for v in values]
    if not data:
        return ""
    if width and len(data) > width:
        step = len(data) / width
        data = [
            data[int(i * step)] if i