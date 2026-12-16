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

Metrics collector
-----------------
``MetricsCollector`` is the low-overhead collector behind the dashboard.  It
records, per task, ``duration_ms``, ``retry_count``, ``tool_call_count``,
``token_cost`` and a ``near_miss`` flag.  A task is flagged as a near miss when
it *succeeded* but required a retry, took a fallback path, or exceeded the p95
duration for its task type.  Records land in ``metrics/collector.jsonl``.

``status --metrics`` renders the collector as a dashboard widget: a 7-day
sparkline per task type plus a near-miss leaderboard.  It also alerts when any
task type's p95 duration rises more than ``P95_RISE_ALERT_THRESHOLD`` (30%)
over its 7-day rolling baseline.

Daily collector
---------------
``DailyCollector`` aggregates the same non-binary signals into one JSON file per
calendar day at ``telemetry/daily/<date>.json``:

``duration_p50_ms`` / ``duration_p95_ms``   latency percentiles for the day
``token_cost_total`` / ``token_cost_p50``   token spend and its median
``tool_calls_total``                        tool calls issued
``retries_total``                           retries issued
``soft_failures``                           tasks that returned success but
                                            required a retry, a fallback path
                                            or produced an empty result
``success_rate``                            hard successes / tasks
``health_score``                            ``1 - (soft_failures / total)``

``health_score`` is reported next to ``success_rate`` so a day that is 100%
"successful" but full of recoveries scores below 1.0.  When a day's p95
duration exceeds the trailing 7-day mean p95 by more than
``P95_RISE_ALERT_THRESHOLD_DAILY`` (40%) an alert is raised by
``p95_rise_alerts`` and surfaced by ``daily-health``.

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
``improve status --metrics``
    prints the 7-day sparkline dashboard, the near-miss leaderboard and any
    p95-duration alerts; exits non-zero (3) when an alert fires.
``improve daily-health [--date YYYY-MM-DD]``
    prints the daily report (success rate, health score, p50/p95 duration,
    token cost, tool calls, retries, soft failures) and any trailing-7-day
    p95-rise alert; exits non-zero (4) when an alert fires.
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
    "revise_plan