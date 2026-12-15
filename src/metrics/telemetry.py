"""Per-task structured telemetry collection, persistence, and aggregation.

Every task executed by the system is instrumented with **raw counters and raw
latency samples only** -- no pre-computed rates or percentiles are ever
persisted:

  * ``task_type``
  * ``latency_ms`` (wall-clock duration of the task, one sample per task)
  * ``input_token_count`` / ``output_token_count``
  * ``tool_call_count``
  * ``retry_count``
  * ``retrieval_hit`` (bool) and ``kb_entry_ids`` (the KB entries that were
    actually retrieved and injected into the prompt)
  * ``outcome``: one of ``completed`` / ``failed`` / ``timeout`` / ``skipped``
  * ``success`` and ``cost_usd`` (used by ``cost_per_success()``)

Counters
--------
Each record contributes to exactly one of the following raw counters:

    tasks_attempted, tasks_completed, tasks_failed,
    tasks_retried,   tasks_timeout,   tasks_skipped

``tasks_attempted`` is the denominator for every rate in the system; it is
incremented once per record, so ``sum(attempted) >= sum(completed + failed +
timeout + skipped)`` whenever a task is still in flight.

Rates (success rate, failure rate, ...) and latency percentiles (p50/p95/p99)
are **never stored**. They are derived at query time by
``MetricsCollector.summarise()`` from the buffered raw records and are always
reported together with their denominator (``tasks_attempted``) so consumers can
judge the statistical weight of a rate.

Storage
-------
Records are buffered in memory and flushed to one append-only JSONL file per
day, laid out as::

    metrics/daily/2024-05-17.jsonl

Each line is a single JSON object holding the raw record fields listed above
(``latency_ms`` is stored as a raw sample, never as a percentile). Only the
most recent ``RETENTION_DAYS`` (90) daily files are kept; older files are
pruned on every ``flush()`` / ``prune()`` call.

CLI
---
The collector is exposed through::

    agent stats --window 7d --group-by task_type

which prints a table of ``count``, ``success_rate``, ``p95_latency_ms``,
``avg_tokens`` and ``avg_cost`` per task type for the requested window.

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
DAILY_DIR = Path("metrics/daily")

OUTCOMES = ("completed", "failed", "timeout", "skipped")


@dataclass
class TaskRecord:
    """One raw, un-aggregated observation of a single task execution."""

    task_type: str
    latency_ms: float
    input_token_count: int = 0
    output_token_count: int = 0
    tool_call_count: int = 0
    retry_count: int = 0
    retrieval_hit: bool = False
    kb_entry_ids: List[str] = field(default_factory=list)
    outcome: str = "completed"
    success: bool = True
    cost_usd: float = 0.0
    ts: float = field(default_factory=time.time)

    @property
    def day(self) -> str:
        return datetime.fromtimestamp(self.ts, tz=timezone.utc).date().isoformat()

    @property
    def total_tokens(self) -> int:
        return self.input_token_count + self.output_token_count


def percentile(samples: Sequence[float], q: float) -> float:
    """Nearest-rank percentile over raw latency samples; 0.0 when empty."""
    if not samples:
        return 0.0
    ordered = sorted(samples)
    rank = max(1, min(len(ordered), math.ceil(q * len(ordered))))
    return float(ordered[rank - 1])


class MetricsCollector:
    """Buffers raw per-task records and flushes them to daily JSONL files."""

    def __init__(self, daily_dir: Path | str = DAILY_DIR) -> None:
        self.daily_dir = Path(daily_dir)
        self._buffer: List[TaskRecord] = []

    # ------------------------------------------------------------------ write

    def record(self, rec: TaskRecord) -> None:
        """Buffer one task record. Called from the task runner's finally block."""
        if rec.outcome not in OUTCOMES:
            raise ValueError(f"unknown outcome {rec.outcome!r}")
        self._buffer.append(rec)

    def flush(self) -> int:
        """Append buffered records to ``metrics/daily/YYYY-MM-DD.jsonl``."""
        if not self._buffer:
            return 0
        by_day: Dict[str, List[TaskRecord]] = defaultdict(list)
        for rec in self._buffer:
            by_day[rec.day].append(rec)
        for day, records in by_day.items():
            path = self.daily_dir / f"{day}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                for rec in records:
                    fh.write(json.dumps(asdict(rec), sort_keys=True) + "\n")
        n = len(self._buffer)
        self._buffer.clear()
        self.prune()
        return n

    def prune(self) -> None:
        """Delete daily files older than ``RETENTION_DAYS``."""
        cutoff = date.today() - timedelta(days=RETENTION_DAYS)
        if not self.daily_dir.exists():
            return
        for path in self.daily_dir.glob("*.jsonl"):
            try:
                day = date.fromisoformat(path.stem)
            except ValueError:
                continue
            if day < cutoff:
                path.unlink(missing_ok=True)

    # ------------------------------------------------------------------- read

    def iter_records(self, since: float) -> Iterator[TaskRecord]:
        for path in sorted(self.daily_dir.glob("*.jsonl")):
            with path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    data = json.loads(line)
                    if float(data.get("ts", 0.0)) >= since:
                        yield TaskRecord(**data)

    def summarise(
        self, window: str = "7d", group_by: str