```python
"""Structured per-task telemetry for the `system` CLI.

The collector replaces the legacy binary success/failure counter with a
record-per-task telemetry stream:

    {
      "task_id":          str,
      "timestamp":        str,   # ISO-8601, UTC
      "duration_ms":      int,
      "tokens_in":        int,
      "tokens_out":       int,
      "tool_calls":       [str, ...],
      "retry_count":      int,
      "validation_score": float, # 0.0 - 10.0
      "verifier_name":    str,
      "error_class":      str
    }

Records are appended to daily JSONL snapshots under
``data/metrics/daily/YYYY-MM-DD.jsonl`` (UTC calendar day, one JSON object per
line) so that trends can be analysed offline.

Command line usage::

    system metrics --window 7d

prints p50/p95 latency, retry rate, mean validation_score and the top-5
``error_class`` histogram for the requested window.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import threading
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

__all__ = [
    "SCHEMA_VERSION",
    "TaskTelemetry",
    "MetricsSummary",
    "MetricsCollector",
    "parse_window",
    "percentile",
    "add_arguments",
    "register",
    "run",
    "main",
]

SCHEMA_VERSION = 1
UNKNOWN_ERROR_CLASS = "none"
NO_VERIFIER = "unspecified"
VALIDATION_SCORE_MIN = 0.0
VALIDATION_SCORE_MAX = 10.0
TOP_N_ERROR_CLASSES = 5
DEFAULT_WINDOW = "7d"
DAILY_DIRNAME = "daily"
METRICS_ROOT = Path(os.environ.get("SYSTEM_METRICS_DIR", "data/metrics"))

_WINDOW_UNITS = {
    "s": timedelta(seconds=1),
    "m": timedelta(minutes=1),
    "h": timedelta(hours=1),
    "d": timedelta(days=1),
    "w": timedelta(weeks=1),
}


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def utcnow() -> datetime:
    """Timezone-aware current UTC time."""
    return datetime.now(timezone.utc)


def parse_window(spec: str) -> timedelta:
    """Parse a human window spec such as ``