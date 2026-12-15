```python
#!/usr/bin/env python3
"""Leading-indicator telemetry for the self-improvement loop.

A zero-failure rate is not a signal: the loop has nothing to act on.  This
module records *leading* indicators -- the things that go wrong but were
recovered from -- and persists them to ``metrics/leading.jsonl`` so that
``improve health`` can report degradation before it becomes an outage.

Recorded per task
-----------------
``retry_count``            retries issued for the task
``plan_revisions``         how many times the plan was rewritten pre-execution
``tool_call_error_rate``   non-fatal tool errors recovered from / tool calls
``verification_score``     0.0-1.0 score from the verification stage
``duration_s``             wall-clock duration (window p50/p95 derived)
``token_cost``             tokens consumed (window median derived)
``near_miss``              True when any trigger fires:
                             retries >= 1
                             duration > 2x window p50
                             token_cost > 3x window median
                             at least one recovered tool error

CLI
---
``improve health --window 7d``
    prints Near-Miss Rate, Recovery Rate and a Cost-per-Task trend, and exits
    non-zero (2) when the near-miss rate rises more than 20% week-over-week.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

__all__ = [
    "TaskTelemetry",
    "task_span",
    "record_retry",
    "revise_plan",
    "record_tool_call",
    "record_tool_error",
    "set_verification_score",
    "add_token_cost",
    "write_record",
    "read_records",
    "health_report",
    "health_command",
    "main",
]

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

METRICS_DIR = Path(os.environ.get("IMPROVE_METRICS_DIR", "metrics"))
LEADING_JSONL = Path(os.environ.get("IMPROVE_LEADING_JSONL", str(METRICS_DIR / "leading.jsonl")))

NEAR_MISS_RETRY_THRESHOLD = 1
NEAR_MISS_DURATION_MULTIPLIER = 2.0
NEAR_MISS_COST_MULTIPLIER = 3.0

WEEK_OVER_WEEK_LIMIT = 0.20          # >20% relative rise in near-miss rate
WEEK_OVER_WEEK_EXIT_CODE = 2

BASELINE_WINDOW = int(os.environ.get("IMPROVE_BASELINE_WINDOW", "50"))

_UNIT_SECONDS = {"m": 60, "h": 3600, "d": 86400, "w": 604800}


# --------------------------------------------------------------------------- #
# Small numeric helpers
# --------------------------------------------------------------------------- #

def percentile(values: Sequence[float], p: float) -> float:
    """Linear-interpolation percentile; ``p`` in