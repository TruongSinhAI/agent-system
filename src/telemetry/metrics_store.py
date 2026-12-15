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
    "DEFAULT_ROOT",
    "EVENT_FIELDS",
    "DIMENSIONS",
    "parse_window",
    "estimate_cost",
    "percentile",
    "main",
]

SCHEMA_VERSION = "1.0"

DEFAULT_ROOT = Path("data/telemetry")

EVENT_FIELDS: Tuple[str, ...] = (
   