"""Task telemetry, hourly rollups, and the `stats` CLI command.

Per-task telemetry (duration_ms, token_in, token_out, cost_usd) is buffered in
memory and rolled up into hourly aggregates persisted at
``metrics/rollups.parquet``.  The ``stats`` CLI reads those rollups to report
volume, outcome mix, latency percentiles, cost (total and per task type) and a
week-over-week delta column.  ``stats --watch`` renders a 5-second refreshing
dashboard widget.
"""

from __future__ import annotations

import argparse
import math
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

try:  # pragma: no cover - optional dependency
    import pandas as pd
except Exception:  # pragma: no cover
    pd = None  # type: ignore[assignment]

try:  # pragma: no cover - optional dependency
    import pyarrow as pa
    import pyarrow.parquet as pq
except Exception:  # pragma: no cover
    pa = None  # type: ignore[assignment]
    pq = None  # type: ignore[assignment]


ROLLUPS_PATH = Path("metrics") / "rollups.parquet"
WATCH_INTERVAL_SEC = 5.0

WINDOWS: Dict[str, int] = {"24h": 24, "7d": 168, "30d": 720}

STATUS_SUCCESS = "success"
STATUS_DEGRADED = "degraded"
STATUS_FAIL = "fail"
STATUSES = (STATUS_SUCCESS, STATUS_DEGRADED, STATUS_FAIL)

# hour, task_type, tasks, success, degraded, fail,
# duration_ms (list, kept for exact percentiles), token_in_sum, token_out_sum,
# cost_usd_sum, kb_added_sum, kb_distilled_sum
ROLLUP_COLUMNS = [
    "hour",
    "task_type",
    "tasks",
    "success",
    "degraded",
    "fail",
    "duration_ms",
    "token_in_sum",
    "token_out_sum",
    "cost_usd_sum",
    "kb_added_sum",
    "kb_distilled_sum",
]

PERCENTILES = (50, 95, 99)


# --------------------------------------------------------------------------
# telemetry
# --------------------------------------------------------------------------


@dataclass
class TaskRecord:
    """A single completed task's telemetry."""

    task_type: str
    status: str
    duration_ms: float
    token_in: int
    token_out: int
    cost_usd: float
    kb_added: float = 0.0
    kb_distilled: float = 0.0
    ts: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def hour_bucket(self) -> datetime:
        return self.ts.replace(minute=0, second=0, microsecond=0)


_BUFFER: List[TaskRecord] = []


def record_task(
    task_type: str,
    status: str,
    duration_ms: float,
    token_in: int,
    token_out: int,
    cost_usd: float,
    kb_added: float = 0.0,
    kb_distilled: float = 0.0,
    ts: Optional[datetime] = None,
) -> TaskRecord:
    """Record telemetry for one finished task and queue it for rollup."""

    if status not in STATUSES:
        raise ValueError(f"unknown status {status!r}; expected one of {STATUSES}")
    rec = TaskRecord(
        task_type=task_type,
        status=status,
        duration_ms=float(duration_ms),
        token_in=int(token_in),
        token_out=int(token_out),
        cost_usd=float(cost_usd),
        kb_added=float(kb_added),
        kb_distilled=float(kb_distilled),
        ts=ts or datetime.now(timezone.utc),
    )
    _BUFFER.append(rec)
    return rec


def flush_rollups(path: Path = ROLLUPS_PATH) -> int:
    """Fold buffered records into the hourly rollup parquet. Returns rows added."""

    if not _BUFFER:
        return 0
    batch, _BUFFER[:] = _BUFFER[:], []

    agg: Dict[tuple, Dict[str, object]] = {}
    for rec in batch:
        key = (rec.hour_bucket(), rec.task_type)
        row = agg.setdefault(
            key,
            {
                "hour": rec.hour_bucket(),
                "task_type": rec.task_type,
                "tasks": 0,
                "success": 0,
                "degraded": 0,
                "fail": 0,
                "duration_ms": [],
                "token_in_sum": 0,
                "token_out_sum": 0,
                "cost_usd_sum": 0.0,
                "kb_added_sum": 0.0,
                "kb_distilled_sum": 0.0,
            },
        )
       