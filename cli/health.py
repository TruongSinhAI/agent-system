```python
#!/usr/bin/env python3
"""Health scorecard CLI.

    python -m cli.health --window 24h

Computes, for a trailing time window, the operational health of the task
pipeline:

  * throughput          tasks per hour
  * success_rate        successful tasks / all tasks
  * latency p50 / p95   wall-clock task duration, milliseconds
  * token_cost_per_task total tokens consumed / tasks
  * retry_rate          tasks that needed more than one attempt / all tasks
  * near_miss           tasks that succeeded only after a retry or a fallback

Thresholds live in ``config/health.yaml``.  The process exits 0 when every
metric is inside its threshold and 1 as soon as one breaches, which makes the
command usable directly as a cron / CI alerting gate.

Exit codes
----------
0  all metrics within threshold
1  at least one metric breached its threshold
2  usage, configuration or I/O error
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

__all__ = ["main", "compute_metrics", "parse_window", "load_config"]

DEFAULT_CONFIG_PATH = os.path.join("config", "health.yaml")
DEFAULT_LOG_PATH = os.path.join("logs", "tasks.jsonl")

SUCCESS_STATUSES = {"ok", "success", "succeeded", "pass", "passed", "done", "complete"}
FAILURE_STATUSES = {"error", "fail", "failed", "timeout", "cancelled", "canceled", "abort"}

DEFAULT_CONFIG: Dict[str, Any] = {
    "log": DEFAULT_LOG_PATH,
    "window": "24h",
    "on_empty": "warn",  # warn | pass | fail
    "thresholds": {
        "throughput_per_hour": {"min": 1.0},
        "success_rate": {"min": 0.95},
        "latency_p50_ms": {"max": 800.0},
        "latency_p95_ms": {"max": 2500.0},
        "token_cost_per_task": {"max": 4000.0},
        "retry_rate": {"max": 0.15},
        "near_miss_count": {"max": 12},
    },
}


# --------------------------------------------------------------------------- #
# window parsing
# --------------------------------------------------------------------------- #

_UNIT_SECONDS = {"s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
                 "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
                 "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
                 "d": 86400, "day": 86400, "days": 86400,
                 "w": 604800, "week": 604800, "weeks": 604800}


def parse_window(spec: str) -> timedelta:
    """Parse '24h', '30m', '90s', '7d' or a bare number (hours)."""
    text = str(spec).strip().lower()
    if not text:
        raise ValueError("empty window")
    digits = 0
    while digits < len(text) and (text[digits].isdigit() or text[digits] == "."):
        digits += 1
    if digits == 0:
        raise ValueError(f"cannot parse window {spec!r}")
    value = float(text[:digits])
    unit = text[digits:].strip() or "h"
    if unit not in _UNIT_SECONDS:
        raise ValueError(f"unknown window unit {unit!r} in {spec!r}")
    return timedelta(seconds=value * _UNIT_SECONDS[unit])


# --------------------------------------------------------------------------- #
# config loading (PyYAML when available, tiny fallback parser otherwise)
# --------------------------------------------------------------------------- #

def _coerce_scalar(raw: str) -> Any:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    low = text.lower()
    if low in ("true", "yes", "on"):
       