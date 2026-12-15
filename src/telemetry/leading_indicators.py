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

Near-miss scoring
-----------------
``near_miss_score`` is a 0-1 graded score (not a boolean) computed from five
non-failure signals, each normalised against a rolling per-task-type baseline:

``retry_count``                 retries issued, saturating at 3
``tool_call_count``             tool calls vs. the task-type median
``duration_s``                  wall-clock latency vs. the task-type p95
``token_cost``                  tokens vs. the task-type p95
``validation_warnings``         output-validation warnings emitted

Tasks scoring above ``NEAR_MISS_SCORE_THRESHOLD`` (0.7) are auto-queued as KB
extraction candidates in ``telemetry/kb_extraction_queue.jsonl`` even though
they "succeeded".

HTTP
----
``GET /metrics/leading-indicators``
    7-day trend of the mean near-miss score plus the top 5 worst-scoring
    task types.

CLI
---
``improve health --window 7d``
    prints Near-Miss Rate, Recovery Rate and a Cost-per-Task trend, and exits
    non-zero (2) when the near-miss rate rises more than 20% week-over-week.
``improve leading-indicators``
    prints the same payload served by the HTTP route.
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
    "score_near_miss",
    "near_miss_score",
    "write_near_miss",
    "read_near_misses",
    "queue_kb_extraction",
    "leading_indicators",
    "leading_indicators_handler",
    "main",
]

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

METRICS_DIR = Path(os.environ.get("IMPROVE_METRICS_DIR", "metrics"))
LEADING_JSONL = Path(os.environ.get("IMPROVE_LEADING_JSONL", str(METRICS_DIR / "leading.jsonl")))

TELEMETRY_DIR = Path(os.environ.get("IMPROVE_TELEMETRY_DIR", "telemetry"))
NEAR_MISSES_JSONL = Path(
    os.environ.get("IMPROVE_NEAR_MISSES_JSONL", str(TELEMETRY_DIR / "near_misses.jsonl"))
)
KB_QUEUE_JSONL = Path(
    os.environ.get("IMPROVE_KB_QUEUE_JSONL", str(TELEMETRY_DIR / "kb_extraction_queue.jsonl"))
)

NEAR_MISS_RETRY_THRESHOLD = 1
NEAR_MISS_DURATION_MULTIPLIER = 2.0
NEAR_MISS_COST_MULTIPLIER = 3.0

# Graded near-miss score: any task above this is a KB extraction candidate.
NEAR_MISS_SCORE_THRESHOLD = float(os.environ.get("IMPROVE_NEAR_MISS_THRESHOLD", "0.7"))

# Relative weight of each non-failure signal in ``near_miss_score``.
NEAR_MISS_WEIGHTS: Dict[str, float] = {
    "retry": 0.25,
    "tool_call_ratio": 0.20,
    "latency_p95": 0.25,
    "token_p95": 0.20,
    "validation_warnings": 0.10,
}

# Saturation points: a signal is fully weighted once it reaches these values.
RETRY_SATURATION = 3
TOOL_CALL_RATIO_SATURATION = 2.0     # 2x the task-type median
LATENCY_P95_SATURATION = 2.0         # 2x the task-type p95
TOKEN_P95_SATURATION = 2.0           # 2x the task-type p95
WARNING_SATURATION = 3

TREND_DAYS = 7
TOP_WORST_TASK_TYPES = 5

WEEK_OVER_WEEK_LIMIT = 0.20          # >20% relative rise in near-miss rate
WEEK_OVER_WEEK_EXIT_CODE = 2

BASELINE_WINDOW = int(os.environ.get("IMPROVE_BASELINE_WINDOW", "50"))

_UNIT_SECONDS = {"m": 60, "h": 3600, "d": 86400, "w": 604800}


# --------------------------------------------------------------------------- #
# Small numeric helpers
# --------------------------------------------------------------------------- #

def percentile(values: Sequence[float], p: float) -> float:
    """Linear-interpolation percentile; ``p`` in ``[0, 100]``."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (len(ordered) - 1) * (p / 100.0)
    low = math.floor(rank)
    high =