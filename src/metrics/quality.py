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

The final layer is the continuous quality dimension.  success is binary and
has saturated at 100% for every mature task_type, so it no longer carries any
information; four continuous signals are recorded per task instead:

    latency_ms      wall-clock cost of the task
    token_cost      spend attributable to the task
    retry_count     tool retries -- not task failures, so a task that
                    ultimately succeeds still shows its churn
    edit_distance   character-level diff between the agent's output and the
                    final accepted output, 0 when nobody touches it

They are published as p50/p95 per task_type by the existing report, and any
task_type whose p95 latency or p95 token_cost exceeds 2x its own trailing
30-day median is flagged as a spike.

The layer added here is the self-reported quality score.  Every task now also
carries

    latency_ms      wall-clock cost of the task
    token_cost      spend attributable to the task
    retry_count     retries that never surfaced as a failure
    confidence      the task's own self-reported confidence, 0..1

Each record is appended to metrics/task_quality.jsonl and

    quality_report(window='7d')

returns p50/p95 latency, avg token_cost and a `near_misses` list holding every
task that succeeded but retried, exceeded 2x the window's median latency, or
scored confidence < 0.7.  The same numbers drive the dashboard widget

    Health beyond success rate

and the command line surface

    cli report --quality
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field, asdict
from statistics import median
from typing import Any, Dict, Iterable, List, Optional, Sequence

METRICS_DIR = os.environ.get("TASK_METRICS_DIR", "metrics")
QUALITY_LOG = os.path.join(METRICS_DIR, "task_quality.jsonl")
NEAR_MISS_LOG = os.path.join(METRICS_DIR, "near_misses.jsonl")

NEAR_MISS_CONFIDENCE_FLOOR = 0.7
NEAR_MISS_LATENCY_MULTIPLIER = 2.0

_WINDOW_RE = re.compile(r"^(\d+)([mhdw])$")
_WINDOW_UNIT_DAYS = {"m": 1 / 30.0, "h": 1 / 24.0, "d": 1.0, "w": 7.0}

DASHBOARD_WIDGETS = (
    "Success rate",
    "p95 latency",
    "Retry rate",
    "KB hit rate",
    "Health beyond success rate",
)


def window_seconds(window: str) -> float:
    """Parse '7d' / '30d' / '12h' / '4w' into a number of seconds."""
    match = _WINDOW_RE.match(window.strip())
    if not match:
        raise ValueError(f"unparseable window: {window!r}")
    return float(match.group(1)) * _WINDOW_UNIT_DAYS[match.group(2)] * 86400.0


@dataclass
class TaskQualityRecord:
    """One row of the per-task quality log."""

    task_id: str
    task_type: str
    ts: float
    success