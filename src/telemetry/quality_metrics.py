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

Near-miss telemetry (added): every task also records
  * retry_count            -- retries before final outcome
  * self_corrections       -- tool calls rejected by the harness, or re-issued
                              with different arguments (a "do-over" signal)
  * latency_p50 / latency_p95 -- per-task attempt latency percentiles (ms)
  * token_cost             -- tokens consumed (prompt + completion)
  * human_intervention_flag-- set when a human had to step in (approve, redo,
                              supply missing input, or override the outcome)

A daily "silent failure" digest lists tasks that reported success yet carried
>=1 retry or >=1 self-correction -- i.e. tasks that were not *clean* successes.

Non-binary quality tracking (added): a 100% success rate hides how *well* a task
ran, so every task also emits a quality record carrying
  * latency_p50 / latency_p95   -- per-task attempt latency percentiles (ms)
  * token_cost                  -- tokens consumed, aggregated per task_type
  * retry_count / repair_count  -- retries plus downstream repair passes
  * first_pass_correctness      -- score from any downstream validation
                                   (1.0 = correct on the first pass, 0.0 = not)
Those records are appended to `data/telemetry/quality.jsonl`, and a 7-day
rolling baseline is computed per task_type. Any task whose latency or cost
exceeds 2x its baseline is flagged `degraded` even when it succeeds.

Quality dashboard signals (added): because the headline success rate is
saturated at 100%, four non-binary signals are tracked per task and surfaced
through the `status --quality` widget:
  1. retry_count                   -- attempts before the task settled
  2. output_validation_warnings    -- schema / parse / length check failures
  3. latency_p50 / latency_p95     -- per task_type latency percentiles (ms)
  4. tokens_and_estimated_cost     -- per task_type token burn + USD estimate
They are appended to `data/metrics/quality.jsonl` (append-only, one JSON object
per line) and rendered as a 7-day sparkline table plus a "regression watch"
section that flags any task_type whose p95 latency or warning rate rose >25%
week-over-week.

Metrics are appended to `data/metrics.jsonl` (one JSON object per line,
append-only; later amendments for the same run_id are folded in at read time).

CLI:
    python task_runner_metrics.py report quality [--days 7] [--json]
    python task_runner_metrics.py digest --last 7d [--json]
    python task_runner_metrics.py widget success-vs-clean-success [--json]
    python task_runner_metrics.py quality baseline [--days 7] [--json]
    python task_runner_metrics.py status --quality [--days 7] [--json]
    python task_runner_metrics.py demo            # synthetic run for smoke testing

Alerts (logged at WARN):
    * p95 duration up >25% week-over-week
    * soft-failure rate >5%
    * silent-failure (near-miss) rate >10% of "successful" tasks
    * task degraded vs its 7-day task_type baseline (>=2x latency or cost)
    * task_type p95 latency or warning rate up >25% week-over-week (regression watch)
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
SILENT_FAILURE_RATE_THRESHOLD = 0.10
REINVOCATION_WINDOW_S = 120

# --------------------------------------------------------------------------- #
# Quality dashboard configuration (non-binary signals)
# --------------------------------------------------------------------------- #

QUALITY_PATH = Path(os.environ.get("TASK_QUALITY_PATH", "data/metrics/quality.jsonl"))
QUALITY_WINDOW_DAYS = 7
QUALITY_REGRESSION_PCT = 25.0