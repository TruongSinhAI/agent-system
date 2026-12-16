#!/usr/bin/env python3
"""
Task quality metrics.

Adds a soft-failure detector to the task runner: every task is scored 0-100 on
three axes -- completeness (were the expected outputs produced?), rework (was
the task retried / re-prompted?) and human_correction (did a user edit the
result?).  The score is emitted as `quality_score` next to the existing
success/fail flag in the daily metrics log, and a new subcommand

    metrics quality --since 7d

reports the mean, the p10 tail and the 20 lowest-scoring tasks (with their
input_signature) over an arbitrary lookback window.

On top of that this module carries a quality + latency layer so that
`success` is no longer the only signal a task emits.  Per task it records

    quality_score      0..1, from output validation checks / self-critique
    latency_ms         wall-clock cost of the task
    retry_count        internal retries that never surfaced as a failure
    tool_call_count    number of tool invocations the task made

The daily report publishes p50/p95/p99 latency and the mean quality_score
alongside success_rate, and counts `near_miss` (retry_count > 0 or
quality_score < 0.7).  near_miss is the leading indicator: it replaces
failed_tasks as the trigger for investigation.

This module also carries the near-miss detector and its reporting surface:

    near_misses table   one row per near-miss task, persisted to disk
    daily summary line  success_rate, p50/p95 duration, tokens/task,
                        retry_rate, near_miss_count, kb_hit_rate
    dashboard widget    four 7-day sparklines (success rate, p95 latency,
                        retry rate, KB hit rate)

Finally it carries the composite quality-scoring layer that runs alongside the
binary success flag.  For every task it computes latency_ms, token_cost,
retry_count, verification_score (0-1 from an automated checker covering output
schema validity, non-empty result, absence of truncation and absence of error
strings in the output) and a composite quality

    quality = 0.4*verification + 0.3*latency_percentile + 0.3*(1 - normalized_cost)

Each record is appended to metrics/quality.jsonl and

    metrics summary --window 7d

returns p50/p95 latency, mean quality and cost per task type.

The last layer is the saturation-aware metrics layer.  Once a task type runs
cleanly its success_rate pins at 100.0% and stops discriminating, so four
graded signals are computed per task instead:

    latency_p50/p95/max   per task_type, over the report window
    soft_failure          retry_count > 0 even when the task ultimately succeeds
    tokens_per_successful_task   cost-efficiency score
    first_attempt_success_rate  successes with retry_count == 0 / total

They are published by

    metrics report --window 7d --by task_type

and `--alert` fires when p95 latency rises more than 25% week-over-week or
when soft_failure_rate exceeds 5% for any task_type with volume >= 20.

The newest layer is per-task quality scoring, which grades every task -- not
only the failed ones -- against the median of its own task_type:

    latency_vs_p50             wall-clock cost relative to the task_type p50
    token_cost_vs_p50          spend relative to the task_type p50
    tool_call_count_vs_p50     tool churn relative to the task_type p50
    retry_count                invisible retries, scored 1.0 -> 0.0
    output_length_vs_task_type_norm  length vs. the task_type norm, so both
                                     stubs and bloat are penalised

    score = 0.25*latency_vs_p50 + 0.20*token_cost_vs_p50
          + 0.15*tool_call_count_vs_p50 + 0.20*(1 - retry_penalty)
          + 0.20*output_length_norm

One row per task is appended to metrics/quality_scores.jsonl and any task in
the worst decile of that distribution is flagged a near-miss -- even when
success is true -- and appended to metrics/near_misses.jsonl.  The medians
themselves are readable through

    metrics p50 --metric latency|tokens|tool_calls
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Scoring model
# --------------------------------------------------------------------------- #

WEIGHTS = {
    "completeness": 50,       # expected outputs present
    "rework": 25,             # retries / re-prompts
    "human_correction": 25,   # user edited the result
}

# Points retained for a given number of retries / re-prompts.
REWORK_TABLE = {0: 1.00, 1: 0.72, 2: 0.40, 3: 0.16}
REWORK_FLOOR = 0.04

# Points retained for a given fraction of the result that a human rewrote.
EDIT_TABLE = [(0.00, 1.00), (0.10, 0.72), (0.35, 0.40), (0.70, 0.16)]
EDIT_FLOOR = 0.04

# --------------------------------------------------------------------------- #
# Quality + latency layer
# --------------------------------------------------------------------------- #

# A task is a near miss when it needed an invisible retry or when the
# validator / self-critique was not confident enough.
NEAR_MISS_QUALITY_THRESHOLD = 0.7

# Latency percentiles published by the daily report.
LATENCY_PERCENTILES = (50, 95, 99)

# near_miss is the leading indicator; failed_tasks no longer triggers it.
INVESTIGATION_TRIGGER = "near_miss"

# --------------------------------------------------------------------------- #
# Near-miss detector
# --------------------------------------------------------------------------- #

# A task is a near miss when it retried at least this many times.
NEAR_MISS_RETRY_THRESHOLD = 1

# Duration / token counts above this multiple of the rolling p95 for the
# task_type are near misses.
NEAR_MISS_P95_MULTIPLIER = 3.0

# An agent self-reported confidence below this is a near miss.
NEAR_MISS_CONFIDENCE_THRESHOLD = 0.6

# Rolling window (in days) used to compute per-task_type p95 baselines.
P95_WINDOW_DAYS = 14

# Sparkline window rendered by the dashboard widget.
DASHBOARD_WINDOW_DAYS = 7

NEAR_MISSES_TABLE = "near_misses"

SPARKLINE_BARS = " .:-=+*#%@"

# --------------------------------------------------------------------------- #
# Composite quality-scoring layer
# --------------------------------------------------------------------------- #

# Weights of the composite quality score.  They must sum to 1.0.
QUAL