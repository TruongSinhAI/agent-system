```python
#!/usr/bin/env python3
"""
metrics — dashboard widget for task-run telemetry.

Renders four panels:
  1. Latency p50/p95/p99 per task_type, with a sparkline of the p95 trend.
  2. token_cost and estimated $ per day, with a 7-day trend.
  3. retry_count histogram.
  4. "Silent failure" panel: tasks that exited 0 but produced empty output,
     sub-threshold output length, or triggered a validator warning.

Usage:
  metrics [--source PATH] [--window DAYS] [--min-bytes N] [--json]
  metrics --panel task-health [--source PATH] [--window DAYS]
  metrics dashboard [--source PATH] [--window DAYS] [--json]
  metrics report --daily [--source PATH] [--knowledge PATH] [--html]
  metrics report --daily --stale-knowledge [--archive-days N]

`--json` emits a single machine-readable object on stdout for piping:
  metrics --json | jq '.panels.silent_failures[].task_id'

The same four signals are exposed as the `TaskHealthPanel` dashboard widget:
  system dashboard --panel task-health

`metrics dashboard` is the widget set that reports what a binary success rate
hides: p50/p95 duration per task_type, token cost per task_type, retry-count
distribution, tool-call fan-out, and a 7-day sparkline of each. A
"regression flags" row turns amber when p95 duration or token cost rises more
than 25% over the trailing 7-day mean, even when success rate stays at 100%.

`metrics report --daily` renders the human-readable daily summary — tasks
executed, success rate, p50/p95 duration, tool-call count per task, and
knowledge entries added/promoted today — each with a 7-day sparkline, and
persists the snapshot to metrics/history/YYYY-MM-DD.json so trends stay
queryable. `--stale-knowledge` appends a section listing entries with
hit_count == 0 for 30+ days, flagged for archival.

`MetricsDashboard` is the object-oriented surface for the same widget set. It
renders four panels beyond the success-rate line:
  1. latency p50/p95 per task_type
  2. token cost per task_type and daily spend
  3. retry/attempt-count distribution
  4. a "silent failure" detector flagging tasks marked SUCCESS that ran
     > 3x p95 for their task_type, made zero tool calls on a task_type that
     normally uses tools, or produced empty output
It is exposed both as `metrics dashboard --window 7d` and as a `GET /metrics`
JSON endpoint (see `serve_metrics`).
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence

SPARK_RAMP = " .:-=+*#%@"
CURRENCY = os.environ.get("METRICS_CURRENCY", "USD")
PRICE_PER_1K = float(os.environ.get("METRICS_PRICE_PER_1K", "0.002"))

# Signal tuning — success rate is saturated at 100.0%, so the panel is built
# from four non-saturated signals instead.
TREND_DAYS = 7
BASELINE_DAYS = 30
FLAG_THRESHOLD = 0.20          # 7-day mean vs trailing 30-day baseline
EXPECTED_OUTPUT_BYTES = 2048   # reference length for the length-deviation proxy
TOOL_ERROR_WITHIN_SUCCESS_RATE = 0.02

# Regression flags — amber when a 7-day metric exceeds the trailing 7-day mean
# by more than this ratio, regardless of success rate.
REGRESSION_RATIO = 1.25        # >25% above the trailing 7-day mean
AMBER = "\033[33m"
RESET = "\033[0m"

# Daily report / knowledge defaults.
HISTORY_DIR = os.environ.get("METRICS_HISTORY_DIR", "metrics/history")
STALE_KNOWLEDGE_DAYS = 30      # hit_count == 0 for this long → archival candidate

# Silent-failure detector tuning.
SILENT_DURATION_MULTIPLE = 3.0   # duration > 3x p95 for the task_type
SILENT_MIN_SAMPLES = 4           # p95 needs at least this many runs to be trusted


# --------------------------------------------------------------------------- #
# model
# --------------------------------------------------------------------------- #
@dataclass
class TaskRun:
    task_id: str
    task_type: str
    started_at: str                 # ISO-8601
    duration_s: float
    exit_code: int
    output_bytes: int
    token_cost: int
    retry_count: int
    validator_warnings: List[str] = field(default_factory=list)
    turn_count: int = 0
    tool_errors: int = 0


@dataclass
class KnowledgeEntry:
    entry_id: str
    title: str
    created_at: str                 # ISO-8601
    promoted_at: Optional[str] = None
    hit_count: int = 0
    last_hit_at: Optional[str] = None


# --------------------------------------------------------------------------- #
# loading
# --------------------------------------------------------------------------- #
def load_runs(path: Optional[str]) -> List[TaskRun]:
    if not path:
        return []
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    rows = raw.get("runs", raw) if isinstance(raw, dict) else raw
    return [
        TaskRun(
            task_id=r["task_id"],
            task_type=r.get("task_type", "unknown"),
            started_at=r["started_at"],
            duration_s=float(r.get("duration_s", 0.0)),
            exit_code=int(r.get("exit_code", 0)),
            output_bytes=int(r.get("output_bytes", 0)),
            token_cost=int(r.get("token_cost", 0)),
            retry_count=int(r.get("retry_count", 0)),
            validator_warnings=list(r.get("validator_warnings", [])),
            turn_count=int(r.get("turn_count", r.get("retry_count", 0))),
            tool_errors=int(r.get("tool_errors", 0)),
        )
        for r in rows
    ]


def load_knowledge(path: Optional[str]) -> List[KnowledgeEntry]:
    if not path:
        return []
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    rows = raw.get("entries", raw) if isinstance(raw, dict) else raw
    entries: List[KnowledgeEntry] = []
    for r in rows:
        entries.append(
            KnowledgeEntry(
                entry_id=r["entry_id"],
                title=r.get("title", ""),
                created_at=r["created_at"],
                promoted_at=r.get("promoted_at"),
                hit_count=int(r.get("hit_count", 0)),
                last_hit_at=r.get("last_hit_at"),
            )
        )
    return entries


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * (pct / 100.0)
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return ordered[lo] * (1 - frac) + ordered[hi] * frac


def sparkline(values: Sequence[float]) -> str:
    if not values:
        return ""
    lo, hi = min(values), max(values)
    span = hi - lo
    out = []
    for v in values:
        if span <= 0:
            idx = len(SPARK_RAMP) // 2
        else:
            idx = int((v - lo) / span * (len(SPARK_RAMP) - 1))
        out.append(SPARK_RAMP[idx])
    return "".join(out)


def money(amount: float) -> str:
    return f"{CURRENCY} {amount / 