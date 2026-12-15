"""Per-task structured telemetry collection, persistence, and aggregation.

Every task executed by the system is instrumented with **raw counters and raw
latency samples only** -- no pre-computed rates or percentiles are ever
persisted:

  * ``task_type``
  * ``duration_ms`` (alias of ``latency_ms``; wall-clock duration of the task,
    one sample per task)
  * ``p50_latency_ms`` / ``p95_latency_ms`` (per-task percentiles, kept only as
    a convenience mirror of the single raw sample so that consumers reading a
    single line can see the shape of the distribution without a query)
  * ``tokens_in`` / ``tokens_out`` (raw token counts, mirrored by
    ``input_token_count`` / ``output_token_count``)
  * ``cost_usd``
  * ``retry_count``
  * ``tool_call_count``
  * ``retrieval_hit`` (bool) and ``kb_entry_ids`` (the KB entries that were
    actually retrieved and injected into the prompt)
  * ``outcome``: one of ``completed`` / ``failed`` / ``timeout`` / ``skipped``
  * ``success`` (used by ``success_rate()``)
  * ``quality_score``: an integer 1-5 self-rated score produced by a cheap
    verifier pass over the task output; ``0`` means "not scored"

Counters
--------
Each record contributes to exactly one of the following raw counters:

    tasks_attempted, tasks_completed, tasks_failed,
    tasks_retried,   tasks_timeout,   tasks_skipped

``tasks_attempted`` is the denominator for every rate in the system; it is
incremented once per record, so ``sum(attempted) >= sum(completed + failed +
timeout + skipped)`` whenever a task is still in flight.

Rates (success rate, failure rate, ...) and latency percentiles (p50/p95/p99)
are **never stored** as aggregates. They are derived at query time by
``MetricsCollector.summarise()`` from the buffered raw records and are always
reported together with their denominator (``tasks_attempted``) so consumers can
judge the statistical weight of a rate.

Storage
-------
Records are buffered in memory and flushed to a single append-only JSONL file::

    metrics/daily.jsonl

Each line is a single JSON object holding the raw record fields listed above
(``latency_ms`` is stored as a raw sample, never as a percentile). Only the
most recent ``RETENTION_DAYS`` (90) daily records are kept; older records are
pruned on every ``flush()`` / ``prune()`` call.

CLI
---
The collector is exposed through::

    agent stats --window 7d --group-by task_type

which prints a table of ``count``, ``success_rate``, ``p95_latency_ms``,
``avg_tokens`` and ``avg_cost`` per task type for the requested window, and
through::

    agent report --daily

which prints one row per day for the last ``DAILY_REPORT_DAYS`` (7) days with
``volume``, ``success_rate``, ``p95_latency_ms``, ``cost_per_task``,
``retry_rate`` and the ``quality`` distribution (counts of scores 1..5 plus the
unscored bucket), followed by a 7-day trend delta line comparing the most
recent day against the mean of the preceding days.

Wiring
------
``MetricsCollector`` is wired into the task runner's ``finally`` block so that
every code path -- success, exception, timeout and cancellation -- emits
exactly one record; see ``agent/task_runner.py``.
"""

from __future__ import annotations

import json
import math
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence

RETENTION_DAYS = 90
DAILY_FILE = Path("metrics/daily.jsonl")
DAILY_REPORT_DAYS = 7
QUALITY_BUCKETS = (1, 2, 3, 4, 5)

OUTCOMES = ("completed", "failed", "timeout", "skipped")


@dataclass
class TaskRecord:
    """One raw, un-aggregated observation of a single task execution."""

    task_type: str
    duration_ms: float
    p50_latency_ms: float = 0.0
    p95_latency_ms: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    retry_count: int = 0
    tool_call_count: int = 0
    retrieval_hit: bool = False
    kb_entry_ids: List[str] = field(default_factory=list)
    outcome: str = "completed"
    success: bool = True
    quality_score: int = 0
    ts: float = field(default_factory=time.time)

    # -- compatibility aliases for the historical field names ---------------

    @property
    def latency_ms(self) -> float:
        return self.duration_ms

    @property
    def input_token_count(self) -> int:
        return self.tokens_in

    @property
    def output_token_count(self) -> int:
        return self.tokens_out

    @property
    def day(self) -> str:
        return datetime.fromtimestamp(self.ts, tz=timezone.utc).date().isoformat()

    @property
    def total_tokens(self) -> int:
        return self.tokens_in + self.tokens_out


def percentile(samples: Sequence[float], q: float) -> float:
    """Nearest-rank percentile over raw latency samples; 0.0 when empty."""
    if not samples:
        return 0.0
    ordered = sorted(samples)
    rank = max(1, min(len(ordered), math.ceil(q * len(ordered))))
    return float(ordered[rank - 1])


class MetricsCollector:
    """Buffers raw per-task records and flushes them to ``metrics/daily.jsonl``."""

    def __init__(self, daily_file: Path | str = DAILY_FILE) -> None:
        self.daily_file = Path(daily_file)
        self._buffer: List[TaskRecord] = []

    # ------------------------------------------------------------------ write

    def record(self, rec: TaskRecord) -> None:
        """Buffer one task record. Called from the task runner's finally block."""
        if rec.outcome not in OUTCOMES:
            raise ValueError(f"unknown outcome {rec.outcome!r}")
        if not 0 <= rec.quality_score <= 5:
            raise ValueError(f"quality_score out of range: {rec.quality_score!r}")
        self._buffer.append(rec)

    def flush(self) -> int:
        """Append buffered records to ``metrics/daily.jsonl``."""
        if not self._buffer:
            return 0
        self.daily_file.parent.mkdir(parents=True, exist_ok=True)
        with self.daily_file.open("a", encoding="utf-8") as fh:
            for rec in self._buffer:
                fh.write(json.dumps(asdict(rec), sort_keys=True) + "\n")
        n = len(self._buffer)
        self._buffer.clear()
        self.prune()
        return n

    def prune(self) -> None:
        """Drop records older than ``RETENTION_DAYS`` from the daily file."""
        if not self.daily_file.exists():
            return
        cutoff = date.today() - timedelta(days=RETENTION_DAYS)
        keep: List[str] = []
        with self.daily_file.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                try:
                    day = date.fromisoformat(str(data.get("day", "")))
                except ValueError:
                    continue
                if day >= cutoff:
                    keep.append(json.dumps(data, sort_keys=True))
        tmp = self.daily_file.with_suffix(".