```python
#!/usr/bin/env python3
"""Task runner instrumentation: per-task quality/latency metrics + `report quality`.

Records, for every task execution (not just a binary success flag):
  * duration_ms
  * retry_count
  * tool_call_count
  * tokens_used
  * steps_taken
  * soft_failure (bool) -- set when a task reported success but:
      - triggered at least one retry,
      - took a fallback path,
      - produced empty or truncated output,
      - was re-invoked within 120s of a previous "successful" run.

Metrics are appended to `data/metrics.jsonl` (one JSON object per line,
append-only; later amendments for the same run_id are folded in at read time).

CLI:
    python task_runner_metrics.py report quality [--days 7] [--json]
    python task_runner_metrics.py demo            # synthetic run for smoke testing

Alerts (logged at WARN):
    * p95 duration up >25% week-over-week
    * soft-failure rate >5%
"""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import hashlib
import json
import logging
import math
import os
import random
import sys
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence

LOG = logging.getLogger("task_runner.metrics")

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_METRICS_PATH = Path(os.environ.get("TASK_METRICS_PATH", "data/metrics.jsonl"))
TREND_WINDOW_DAYS = 7
COMPARISON_WINDOW_DAYS = 7
P95_WOW_REGRESSION_PCT = 25.0
SOFT_FAILURE_RATE_THRESHOLD = 0.05
REINVOCATION_WINDOW_S = 120.0
TRUNCATION_SENTINELS = ("[truncated]", "...(truncated)", "<truncated>")
MIN_MEANINGFUL_OUTPUT_CHARS = 1

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def day