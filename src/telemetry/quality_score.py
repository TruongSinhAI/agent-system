"""Graded outcome scorer for telemetry tasks.

Runs post-task, computes a 0-100 quality score plus a `near_miss` boolean and
persists both to `src/telemetry/store.db` in a `task_quality` table. Also adds
`quality_score`, `near_miss`, `recovery_count` columns to the existing
`task` schema. Any task with `quality_score < 70` is flagged as a candidate for
the failure-review pipeline even when `status == 'success'`.

Signals:
  (a) retries / self-corrections within the task
  (b) tool calls that returned an error but were recovered from
  (c) output length / verification failures
  (d) latency > p95 for that task_type
  (e) token spend > 2x the task_type median

Quality dimension (0-1):
  `quality_score_01` normalizes the task's `duration_ms` against the moving
  30-day median duration for its `task_type`, then subtracts penalties for
  retries and for tool calls beyond the per-task-type budget. The daily rollup
  is appended to `metrics/quality_trend.jsonl` and surfaced by
  `kb-report --quality`, which prints the 10 lowest-scoring task types.

Composite quality layer (runs alongside the binary success flag):
  A separate 0-100 `composite_quality` is derived from four terms:
  output length / structure validity, retries + self-corrections, wall-clock
  duration versus the per-type baseline, and a cheap heuristic check
  (non-empty output, no error strings, no truncation markers). Every scored
  task is appended to `tasks/<date>.jsonl` as
  `{task_id, type, success, quality_score, retries, duration_ms}`.

CLI:
  `agent score ...`            run the post-task scorer (default behaviour)
  `agent metrics --window 7d`  print per-task-type p50/p95 duration, mean
                               quality score, retry rate, and volume trend
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional, Sequence

DB_PATH = Path(__file__).resolve().parent / "store.db"
METRICS_DIR = Path(__file__).resolve().parent / "metrics"
QUALITY_TREND_PATH = METRICS_DIR / "quality_trend.jsonl"
TASKS_DIR = Path(__file__).resolve().parent / "tasks"

# Weights for the five signals; normalized so the max penalty is 100.
WEIGHT_RETRY = 18.0
WEIGHT_RECOVERY = 14.0
WEIGHT_VERIFICATION = 22.0
WEIGHT_LATENCY = 20.0
WEIGHT_TOKENS =