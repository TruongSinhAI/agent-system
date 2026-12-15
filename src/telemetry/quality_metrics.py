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

Metrics are appended to `data/metrics.jsonl` (one JSON object per line,
append-only; later amendments for the same run_id are folded in at read time).

CLI:
    python task_runner_metrics.py report quality [--days 7] [--json]
    python task_runner_metrics.py digest --last 7d [--json]
    python task_runner_metrics.py widget success-vs-clean-success [--json]
    python task_runner_metrics.py demo            # synthetic run for smoke testing

Alerts (logged at WARN):
    * p95 duration up >25% week-over-week
    * soft-failure rate >5%
    * silent-failure (near-miss) rate >10% of "successful" tasks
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
REINVOCATION_WINDOW_S = 120.0
TRUNCATION_SENTINELS = ("[truncated]", "...(truncated)", "<truncated>")
MIN_MEANINGFUL_OUTPUT_CHARS = 1

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def day_bucket(ts: datetime) -> str:
    """UTC calendar day key used by the daily digest."""
    return ts.astimezone(timezone.utc).date().isoformat()


def parse_window(spec: str) -> timedelta:
    """Parse a window spec such as '7d', '24h', '30m' into a timedelta."""
    spec = (spec or "").strip().lower()
    if not spec:
        return timedelta(days=TREND_WINDOW_DAYS)
    units = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}
    if spec[-1] in units:
        try:
            amount = int(spec[:-1])
        except ValueError:
            amount = TREND_WINDOW_DAYS
        return timedelta(**{units[spec[-1]]: amount})
    try:
        return timedelta(days=int(spec))
    except ValueError:
        return timedelta(days=TREND_WINDOW_DAYS)


def percentile(values: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile; returns 0.0 for an empty sequence."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = max(0, min(len(ordered) - 1, int(math.ceil(pct / 100.0 * len(ordered))) - 1))
    return float(ordered[rank])


def safe_rate(numerator: float, denominator: float) -> float:
    return 0.0 if not denominator else numerator / denominator


def make_run_id() -> str:
    return uuid.uuid4().hex[:12]


# --------------------------------------------------------------------------- #
# Near-miss telemetry
# --------------------------------------------------------------------------- #


@dataclass
class AttemptRecord:
    """Latency of a single attempt within a task run."""

    attempt: int
    duration_ms: float
    tokens_used: int = 0
    tool_call_count: int = 0
    rejected: bool = False
    reissued: bool = False


@dataclass
class NearMissRecord:
    """Per-task near-miss telemetry: was the success *clean*?"""

    run_id: str
    task: str
    ts: str
    day: str
    success: bool = True
    retry_count: int = 0
    self_corrections: int = 0
    tool_call_count: int = 0
    steps_taken: int = 0
    latency_p50: float = 0.0
    latency_p95: float = 0.0
    token_cost: int = 0
    human_intervention_flag: bool = False
    attempts: list[AttemptRecord] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def near_miss(self) -> bool:
        """A 'silent failure': reported success but was not clean."""
        return bool(self.success) and (self.retry_count >= 1 or self.self_corrections >= 1)

    @property
    def clean_success(self) -> bool:
        return bool(self.success) and not self.near_miss

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["near_miss"] = self.near_miss
        d["clean_success"] = self.clean_success
        return d


class NearMissCollector:
    """Accumulates attempts for the in-flight task and emits a NearMissRecord."""

    def __init__(self, run_id: str | None = None, task: str = "unknown") -> None:
        self.run_id = run_id or make_run_id()
        self.task = task
        self.attempts: list[AttemptRecord] = []
        self.human_intervention = False
        self.notes: list[str] = []

    def record_attempt(
        self,
        duration_ms: float,
        tokens_used: int = 0,
        tool_call_count: int = 0,
        rejected: bool = False,
        reissued: bool = False,
    ) -> AttemptRecord:
        rec = AttemptRecord(
            attempt=len(self.attempts) + 1,
            duration_ms=float(duration_ms),
            tokens_used=int(tokens_used),
            tool_call_count=int(tool_call_count),
            rejected=bool(rejected),
            reissued=bool(reissued),
        )
        self.attempts.append(rec)
        if rejected:
            self.notes.append("tool_call_rejected")
        if reissued:
            self.notes.append("tool_call_reissued_with_different_args")
        return rec

    def flag_human(self, reason: str = "human_intervention") -> None:
        self.human_intervention = True
        self.notes.append(reason)

    def build(self, success: bool = True) -> NearMissRecord:
        latencies = [a.duration_ms for a in self.attempts] or [0.0]
        self_corrections = sum(1 for a in self.attempts if a.rejected or