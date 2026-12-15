"""Task telemetry, hourly rollups, and the `stats` CLI command.

Per-task telemetry (duration_ms, token_in, token_out, cost_usd, tool_calls,
quality_score) is buffered in memory, appended verbatim to
``.data/metrics.jsonl``, and rolled up into hourly aggregates persisted at
``metrics/rollups.parquet``.  The ``stats`` CLI reads those records to report
volume, outcome mix, latency percentiles, cost (total and per task type) and a
week-over-week delta column.  ``stats --watch`` renders a 5-second refreshing
dashboard widget.

``system stats --window=7d`` prints a per-task-type table of count, p50/p95
latency, average tokens, average tool calls and average quality score, and
flags any task type whose p95 latency exceeds 3x its median.
``system stats --top-slow`` lists the 10 slowest individual task traces with
their tool-call timelines.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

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
METRICS_JSONL_PATH = Path(".data") / "metrics.jsonl"
WATCH_INTERVAL_SEC = 5.0

WINDOWS: Dict[str, int] = {"24h": 24, "7d": 168, "30d": 720}

STATUS_SUCCESS = "success"
STATUS_DEGRADED = "degraded"
STATUS_FAIL = "fail"
STATUSES = (STATUS_SUCCESS, STATUS_DEGRADED, STATUS_FAIL)

# p95 latency is flagged when it exceeds this multiple of the median (p50).
LATENCY_FLAG_RATIO = 3.0
TOP_SLOW_LIMIT = 10

# hour, task_type, tasks, success, degraded, fail,
# duration_ms (list, kept for exact percentiles), token_in_sum, token_out_sum,
# cost_usd_sum, kb_added_sum, kb_distilled_sum, tool_calls_sum, quality_sum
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
    "tool_calls_sum",
    "quality_sum",
]

PERCENTILES = (50, 95, 99)


# --------------------------------------------------------------------------
# telemetry
# --------------------------------------------------------------------------


@dataclass
class ToolCall:
    """One tool invocation inside a task trace."""

    name: str
    started_ms: float
    duration_ms: float
    ok: bool = True

    def as_dict(self) -> Dict[str, object]:
        return {
            "name": self.name,
            "started_ms": self.started_ms,
            "duration_ms": self.duration_ms,
            "ok": self.ok,
        }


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
    tool_calls: int = 0
    quality_score: float = 0.0
    tool_timeline: List[ToolCall] = field(default_factory=list)
    trace_id: str = ""
    ts: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def hour_bucket(self) -> datetime:
        return self.ts.replace(minute=0, second=0, microsecond=0)

    @property
    def token_total(self) -> int:
        return self.token_in + self.token_out

    def as_dict(self) -> Dict[str, object]:
        return {
            "ts": self.ts.isoformat(),
            "trace_id": self.trace_id,
            "task_type": self.task_type,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "token_in": self.token_in,
            "token_out": self.token_out,
            "cost_usd": self.cost_usd,
            "kb_added": self.kb_added,
            "kb_distilled": self.kb_distilled,
            "tool_calls": self.tool_calls,
            "quality_score": self.quality_score,
            "tool_timeline": [tc.as_dict() for tc in self.tool_timeline],
        }


_BUFFER: List[TaskRecord] = _load_buffer_from_jsonl() if False else []


def record_task(
    task_type: str,
    status: str,
    duration_ms: float,
    token_in: int,
    token_out: int,
    cost_usd: float,
    kb_added: float = 0.0,
    kb_distilled: float = 0.0,
    tool_calls: int = 0,
    quality_score: float = 0.0,
    tool_timeline: Optional[Sequence[ToolCall]] = None,
    trace_id: str = "",
    ts: Optional[datetime] = None,
    sink: Path = METRICS_JSONL_PATH,
) -> TaskRecord:
    """Record telemetry for one finished task and queue it for rollup.

    The record is appended to ``.data/metrics.jsonl`` alongside its status so
    that per-task latency, token/cost and tool-call-count telemetry survives a
    rollup flush and remains available to ``system stats``.
    """

    if status not in STATUSES:
        raise ValueError(f"unknown status {status!r}; expected one of {STATUSES}")
    rec = TaskRecord(
        task_type=task_type,
       