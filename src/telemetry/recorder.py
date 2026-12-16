Task executor with structured telemetry and daily aggregation.

Emits one record per task to SQLite (`data/metrics/tasks.db`) and mirrors a
JSONL line to `logs/tasks.jsonl`:

    {task_id, started_at, ended_at, task_type, latency_ms, token_in, token_out,
     cost_usd, tool_call_count, retry_count, tool_calls[], cache_hit,
     error_class, quality_score, verified}

`verified` remains the boolean success flag; `quality_score` is a 0-1 value
produced by a lightweight self-critique pass and is stored alongside every
other metric so aggregates never need to be recomputed from raw traces.
Latency is recorded per task so the aggregator can derive p50/p95 rather than
storing pre-bucketed values.

A secondary index (logs/index.json) maps task_type -> [(created_at, task_id)]
and created_at -> [task_id]. It is write-only for new records: no backfill is
performed over pre-existing lines.

`--trace` additionally captures the full prompt/response for any task where
retry_count > 0 or latency_ms > the rolling p95, writing to logs/traces.jsonl.

`stats --by task_type` aggregates the log by the task_type label.

`aggregate` rolls the SQLite table up into `data/metrics/daily.json`, emitting
per-day p50/p95 latency, mean cost-per-task, mean tool-call count and the
quality_score distribution, each with a delta against the prior 7-day window.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import (
    Any,
    Callable,
    Deque,
    Dict,
    Iterable,
    Iterator,
    List,
    Optional,
    Tuple,
)

LOG_DIR = Path(os.environ.get("TASK_LOG_DIR", "logs"))
TASKS_FILE = LOG_DIR / "tasks.jsonl"
TRACES_FILE = LOG_DIR / "traces.jsonl"
INDEX_FILE = LOG_DIR / "index.json"
METRICS_DIR = Path(os.environ.get("TASK_METRICS_DIR", "data/metrics"))
DB_FILE = METRICS_DIR / "tasks.db"
DAILY_FILE = METRICS_DIR / "daily.json"
RETENTION_DAYS = 30
P95_WINDOW = 1000  # rolling sample size for the p95 threshold
DELTA_WINDOW_DAYS = 7

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id         TEXT PRIMARY KEY,
    started_at      TEXT NOT NULL,
    ended_at        TEXT NOT NULL,
    day             TEXT NOT NULL,
    task_type       TEXT NOT NULL,
    latency_ms      REAL NOT NULL,
    token_in        INTEGER NOT NULL,
    token_out       INTEGER NOT NULL,
    cost_usd        REAL NOT NULL,
    tool_call_count INTEGER NOT NULL,
    retry_count     INTEGER NOT NULL,
    tool_calls      TEXT NOT NULL,
    cache_hit       INTEGER NOT NULL,
    error_class     TEXT,
    quality_score   REAL NOT NULL,
    verified        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_day_idx ON tasks (day);
CREATE INDEX IF NOT EXISTS tasks_type_idx ON tasks (task_type);
"""


# --------------------------------------------------------------------------
# Record
# --------------------------------------------------------------------------

@dataclass
class TaskRecord:
    task_id: str
    started_at: str
    ended_at: str
    task_type: str
    latency_ms: float
    token_in: int
    token_out: int
    cost_usd: float
    tool_call_count: int
    retry_count: int
    tool_calls: List[str] = field(default_factory=list)
    cache_hit: bool = False
    error_class: Optional[str] = None
    quality_score: float = 0.0
    verified: bool = False

    @property
    def day(self) -> str:
        return self.started_at[:10]


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

class MetricsStore:
    """SQLite-backed store for per-task telemetry."""

    def __init__(self, path: Path = DB_FILE) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path))
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "MetricsStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def insert(self, record: TaskRecord) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO tasks VALUES ("
            ":task_id, :started_at, :ended_at, :day, :task_type, :latency_ms,"
            " :token_in, :token_out, :cost_usd, :tool_call_count, :retry_count,"
            " :tool_calls, :cache_hit, :error_class, :quality_score, :verified)",
            {
                **asdict(record),
                "day": record.day,
                "tool_calls": json.dumps(record.tool_calls),
                "cache_hit": int(record.cache_hit),
                "verified": int(record.verified),
            },
        )
        self._conn.commit()

    def rows_between(self, start: str, end: str) -> List[sqlite3.Row]:
        cur = self._conn.execute(
            "SELECT * FROM tasks WHERE started_at >= ? AND started_at < ?"
            " ORDER BY started_at",
            (start, end),
        )
        return list(cur)

    def purge(self, before: str) -> int:
        cur = self._conn.execute("DELETE FROM tasks WHERE started_at < ?", (before,))
        self._conn.commit()
        return cur.rowcount


# --------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------

def _percentile(values: List[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * pct))))
    return ordered[idx]


def _quality_distribution(scores: List[float]) -> Dict[str, Any]:
    if not scores:
        return {"count": 0, "buckets": {}}
    buckets = {"low": 0, "mid": 0, "high": 0}
    for s in scores:
        if s < 0.5:
            buckets["low"] += 1
        elif s < 0.8:
            buckets["mid"] += 1
        else:
            buckets["high"] += 1
    return {
        "count": len(scores),
        "mean": round(statistics.fmean(scores), 4),
        "buckets": buckets,
    }


def _summarise(rows: Iterable[sqlite3.Row]) -> Dict[str, Any]:
    latencies = [float(r["latency_ms"]) for r in rows]
    costs = [float(r["cost_usd"]) for r in rows]
    tool_calls = [int(r["tool_call_count"]) for r in rows]
    scores = [float(r["quality_score"]) for r in rows]
    return {
        "tasks": len(latencies),
        "latency_p50_ms": _percentile(latencies, 0.50),
        "latency_p95_ms": _percentile(latencies, 0.95),
        "mean_cost_usd": round(statistics.fmean(costs), 6) if costs else None,
        "mean_tool_calls": round(statistics.fmean(tool_calls), 4) if tool_calls else None,
        "quality_score": _quality_distribution(scores),
    }


def _delta(current: Optional[float], prior: Optional[float]) -> Optional[float]:
    if current is None or prior is None:
        return None
    return round(current - prior, 6)


def aggregate(store: MetricsStore, today: Optional[str] = None) -> Dict[str, Any]:
    """Write per-day metrics plus 7-day