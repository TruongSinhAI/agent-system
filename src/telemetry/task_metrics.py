#!/usr/bin/env python3
"""
metrics.py -- per-task metrics collection for the agent runtime.

Task records
------------
Every task the agent executes is recorded as a single structured row:

  * task_id                 unique identifier of the task
  * ts                      UTC timestamp of task completion (ISO-8601)
  * ok                      bool -- task finished without error
  * retries                 number of retries (tool retries + whole-task retries)
  * fallback_used           bool -- a fallback model/path was used
  * tool_calls              number of tool invocations
  * latency_ms              wall-clock time from task start to task completion
  * tokens_in               prompt tokens (streamed usage updates)
  * tokens_out              completion tokens (streamed usage updates)
  * cost_usd                derived from tokens_in/tokens_out and the rate card
  * kb_entries_consulted    number of knowledge-base entries read
  * kb_entries_hit          number of consulted entries that were actually used
  * duration_ms             alias of latency_ms, kept for the TaskMetric view
  * token_in/token_out      aliases of tokens_in/tokens_out
  * retry_count             alias of retries
  * cache_hit               bool -- the task was served from the cache/kv path
  * confidence              float in [0, 1] -- self-reported by the planner
  * task_type               planner-assigned task type (refactor, test, ...)

There is no backfill: collection starts at deploy, so the store is expected to
be empty before the first task and to contain only post-deploy rows.

Persistence
-----------
Records are appended to `metrics/tasks.parquet` (Apache Parquet, append-only).
Each mutation appends a single-row fragment and flushes, so a crash never loses
data. Reads go through the parquet reader; no JSON Lines sidecar is kept.

The TaskMetric collector aggregates the same rows into `metrics/daily.parquet`,
one row per (day, task_type), so dashboards never re-scan the raw log.

Aggregation helpers
-------------------
Derived from the parquet store over an arbitrary window:

  * p50_latency_ms / p95_latency_ms  latency percentiles
  * p50_duration_ms / p95_duration_ms  same, under the TaskMetric naming
  * retry_rate                      share of tasks with retries > 0
  * cost_per_task                   mean cost_usd per task
  * token_burn_per_task_type        tokens_in+tokens_out per task / task_type
  * slowest_task_types              top-N task types by p95 duration

CLI
---
    python metrics.py status --metrics
    python metrics.py status --metrics --json
    python metrics.py status --metrics --metrics-file metrics/tasks.parquet
    python metrics.py start --task-id T1 --model gpt-4o --task-type refactor
    python metrics.py complete --task-id T1 --status success \\
        --tokens-in 1200 --tokens-out 340 --tool-calls 3 --retries 1
    python metrics.py report daily
    python metrics.py report daily --format markdown --days 7
    python metrics.py report daily --format table --no-write
    python metrics.py metrics report --window 7d
    agent metrics summary --window 24h

`status --metrics` prints p50/p95 latency, retry rate, cost per task and the
fallback rate over the stored window.
`agent metrics summary --window 24h` renders the same rollups for the trailing
24 hours as a compact terminal table.
`report daily` renders a compact terminal table plus a Markdown summary
`metrics report --window 7d` prints p50/p95 duration, token burn per task type
and the slowest 10 task types.

Executor wiring
---------------
`install(executor)` registers the collector as a post-hook on any task executor
exposing `add_post_hook(callable)`, so every completion path -- including
retries, fallbacks and cached hits -- emits exactly one TaskMetric row.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

try:  # parquet is the store of record; fall back to a JSONL mirror if absent
    import pyarrow.parquet as pq  # type: ignore
except Exception:  # pragma: no cover - optional dependency
    pq = None


METRICS_DIR = Path(os.environ.get("AGENT_METRICS_DIR", "metrics"))
TASKS_PARQUET = METRICS_DIR / "tasks.parquet"
DAILY_PARQUET = METRICS_DIR / "daily.parquet"

RATE_CARD_USD_PER_1K = {"in": 0.0025, "out": 0.010}

SLOWEST_N = 10
WINDOW_RE = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


# --------------------------------------------------------------------------- #
# record
# --------------------------------------------------------------------------- #
@dataclass
class TaskMetric:
    """One completed task, as recorded by the collector."""

    task_id: str
    ts: str
    task_type: str = "unknown"
    model: str = ""
    ok: bool = True
    duration_ms: int = 0
    token_in: int = 0
    token_out: int = 0
    tool_calls: int = 0
    retry_count: int = 0
    cache_hit: bool = False
    confidence: float = 0.0
    fallback_used: bool = False
    cost_usd: float = 0.0

    # aliases kept so the legacy readers keep working
    @property
    def latency_ms(self) -> int:
        return self.duration_ms

    @property
    def tokens_in(self) -> int:
        return self.token_in

    @property
    def tokens_out(self) -> int:
        return self.token_out

    @property
    def retries(self) -> int:
        return self.retry_count

    @property
    def day(self) -> str:
        return self.ts[:10]

    @property
    def total_tokens(self) -> int:
        return self.token_in + self.token_out

    def to_row(self) -> Dict[str, Any]:
        row = asdict(self)
        row["latency_ms"] = self.duration_ms
        row["tokens_in"] = self.token_in
        row["tokens_out"] = self.token_out
        row["retries"] = self.retry_count
        return row

    @classmethod
    def from_row(cls, row: Dict[str, Any]) -> "TaskMetric":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        kwargs = {k: v for k, v in row.items() if k in known}
        if "duration_ms" not in kwargs and "latency_ms" in row:
            kwargs["duration_ms"] = row["latency_ms"]
        if "token_in" not in kwargs and "tokens_in" in row:
            kwargs["token_in"] = row["tokens_in"]
        if "token_out" not in kwargs and "tokens_out"