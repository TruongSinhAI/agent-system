#!/usr/bin/env python3
"""agent-ops: operational dashboard for the agent loop.

Widget: `dashboard show --widget quality`

Reports, over a rolling 7/30-day window:

  * mean / median task duration
  * mean tool calls per task
  * mean tokens per successful task
  * retry-and-recover count (tasks needing >1 attempt but ultimately succeeding)
  * user-correction rate (tasks followed within 5 minutes by a corrective
    task on the same target)
  * silent_failure_risk = correction_rate * 0.6 + retry_rate * 0.4

Rendered as a table plus a 30-day sparkline per metric, or as JSON with
`--json` for scripting.  Every render persists a daily snapshot to
`data/metrics/daily_snapshots.jsonl` so trends survive log rotation.

Event source: `data/logs/*.jsonl` (JSON lines).  Recognised event shapes:

  {"ts": "...", "type": "task_start", "task_id": "...", "target": "...",
   "attempt": 1, "kind": "normal"|"correction", "trigger": "user"}
  {"ts": "...", "type": "tool_call",  "task_id": "...", "tool": "..."}
  {"ts": "...", "type": "token_usage","task_id": "...", "tokens": 1234}
  {"ts": "...", "type": "task_end",   "task_id": "...",
   "status": "success"|"failure", "attempts": 2}

Missing fields are tolerated; unknown event types are ignored.

Quality & Cost panel
--------------------

Success rate saturates at 100.0% and therefore carries no diagnostic signal.
The `quality` widget replaces it with four tiles, each rendered as a sparkline
with a 7-day trend arrow:

  * latency_p50 / latency_p95  -- task duration percentiles
  * retries_per_task           -- mean count of attempts > 1 per task
  * tokens_per_task            -- mean tokens (and estimated cost) per task
  * near_misses                -- tasks that succeeded but hit a timeout-retry,
                                  an empty result, or a fallback path

Aggregation lives in `metrics/quality.py` (`aggregate_quality`), which reads
the same trace log as the legacy panel so both stay in lockstep.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

DATA_DIR = Path(os.environ.get("AGENT_OPS_DATA", "data"))
LOG_DIR = DATA_DIR / "logs"
METRICS_DIR = DATA_DIR / "metrics"
SNAPSHOT_PATH = METRICS_DIR / "daily_snapshots.jsonl"

CORRECTION_WINDOW_S = 300

# Quality & Cost panel
QUALITY_WINDOWS = (7, 30)
TREND_WINDOW_DAYS = 7
NEAR_MISS_FLAGS = ("timeout_retry", "empty_result", "fallback_path")
COST_PER_1K_TOKENS = 0.002
SPARKLINE_BUCKETS = 30


# --------------------------------------------------------------------------
# event parsing
# --------------------------------------------------------------------------

def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def iter_events(paths: Iterable[Path]) -> Iterator[dict[str, Any]]:
    for path in paths:
        if not path.exists():
            continue
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict):
                    yield event


def log_files() -> list[Path]:
    if not LOG_DIR.exists():
        return []
    return sorted(LOG_DIR.glob("*.jsonl"))


# --------------------------------------------------------------------------
# task reconstruction
# --------------------------------------------------------------------------

@dataclass
class TaskRecord:
    task_id: str
    start: datetime
    end: datetime | None = None
    target: str = ""
    attempts: int = 1
    tool_calls: int = 0
    tokens: int = 0
    status: str = "unknown"
    correction: bool = False
    near_miss: bool = False
    near_miss_flags: list[str] = field(default_factory=list)

    @property
    def duration_s(self) -> float | None:
        if self.end is None:
            return None
        return (self.end - self.start).total_seconds()


def build_tasks(events: Iterable[dict[str, Any]]) -> dict[str, TaskRecord]:
    tasks: dict[str, TaskRecord] = {}
    for event in events:
        etype = event.get("type")
        task_id = event.get("task_id")
        if not task_id:
            continue
        if etype == "task_start":
            ts = _parse_ts(event.get("ts"))
            if ts is None:
                continue
            record = tasks.get(task_id) or TaskRecord(task_id=task_id, start=ts)
            record.start = min(record.start, ts)
            record.target = event.get("target") or record.target
            record.attempts = max(record.attempts, int(event.get("attempt", 1) or 1))
            if event.get("kind") == "correction":
                record.correction = True
            tasks[task_id] = record
        elif etype == "tool_call":
            record = tasks.get(task_id)
            if record is not None:
                record.tool_calls += 1
        elif etype == "token_usage":
            record = tasks.get(task_id)
            if record is not None:
                try:
                    record.tokens += int(event.get("tokens", 0) or 0)
                except (TypeError, ValueError):
                    pass
        elif etype == "task_end":
            record = tasks.get(task_id)
            if record is None:
                continue
            ts = _parse_ts(event.get("ts"))
            if ts is not None:
                record.end = ts
            record.status = event.get("status", record.status)
            try:
                record.attempts = max(record.attempts, int(event.get("attempts", 1) or 1))
            except (TypeError, ValueError):
                pass
            flags = event.get("near_miss") or []
            if isinstance(flags, str):
                flags = [flags]
            for flag in flags:
                if flag in NEAR_MISS_FLAGS:
                    record.near_miss = True
                    if flag not in record.near_miss_flags:
                        record.near_miss_flags.append(flag)
    return tasks


# --------------------------------------------------------------------------
# quality aggregator (mirrors metrics/quality.py::aggregate_quality)
# --------------------------------------------------------------------------

@dataclass
class QualitySummary:
    window_days: int
    tasks: int
    latency_p50: float
    latency_p95: float
    retries_per_task: float
    tokens_per_task: float
    cost_per_task: float
    near_misses: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "window_days": self.window_days,
            "tasks": self.tasks,
            "latency_p50": round(self.latency_p50,