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

# Weights for the five signals; normalized so the max penalty is 100.
WEIGHT_RETRY = 18.0
WEIGHT_RECOVERY = 14.0
WEIGHT_VERIFICATION = 22.0
WEIGHT_LATENCY = 20.0
WEIGHT_TOKENS = 26.0

NEAR_MISS_THRESHOLD = 85
FAILURE_REVIEW_THRESHOLD = 70

# Quality dimension (0-1) tuning.
QUALITY_WINDOW_DAYS = 30
QUALITY_DURATION_PENALTY = 0.35  # per 1.0x of overrun past the median
QUALITY_RETRY_PENALTY = 0.12  # per retry, capped
QUALITY_RETRY_CAP = 0.36
QUALITY_TOOL_PENALTY = 0.05  # per tool call past the budget, capped
QUALITY_TOOL_CAP = 0.30
QUALITY_TOOL_BUDGET = 12  # baseline tool calls allowed per task
QUALITY_TREND_DAYS = 1  # rollup cadence for quality_trend.jsonl


@dataclass
class TaskRecord:
    task_id: str
    task_type: str
    status: str
    latency_ms: float
    token_spend: int
    retries: int = 0
    tool_errors: int = 0
    recovered_tool_errors: int = 0
    output_length: Optional[int] = None
    expected_length: Optional[int] = None
    verification_failed: bool = False
    self_corrections: int = 0
    duration_ms: Optional[float] = None
    retry_count: int = 0
    tokens_used: int = 0
    tool_calls: int = 0
    metadata: dict = field(default_factory=dict)


@dataclass
class QualityResult:
    task_id: str
    quality_score: float
    near_miss: bool
    recovery_count: int
    failure_review_candidate: bool
    signals: dict
    quality_score_01: float = 1.0
    duration_ratio: Optional[float] = None


def _connect(db_path: Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create/extend tables: `task_quality` plus quality columns on `task`."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS task_quality (
            task_id TEXT PRIMARY KEY,
            task_type TEXT NOT NULL,
            quality_score REAL NOT NULL,
            near_miss INTEGER NOT NULL,
            recovery_count INTEGER NOT NULL,
            failure_review_candidate INTEGER NOT NULL,
            retry_count INTEGER NOT NULL DEFAULT 0,
            recovered_tool_errors INTEGER NOT NULL DEFAULT 0,
            verification_failed INTEGER NOT NULL DEFAULT 0,
            latency_ms REAL,
            latency_p95 REAL,
            token_spend INTEGER,
            token_median REAL,
            quality_score_01 REAL,
            duration_ms REAL,
            duration_median REAL,
            duration_ratio REAL,
            tokens_used INTEGER,
            tool_calls INTEGER,
            tool_budget INTEGER,
            scored_at TEXT DEFAULT (datetime('now'))
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_task_quality_score "
        "ON task_quality(quality_score)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_task_quality_review "
        "ON task_quality(failure_review_candidate)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_task_quality_type_score "
        "ON task_quality(task_type, quality_score_01)"
    )

    existing = {
        row[1] for row in conn.execute("PRAGMA table_info(task)").fetchall()
    }
    migrations = (
        ("quality_score", "REAL"),
        ("near_miss", "INTEGER"),
        ("recovery_count", "INTEGER"),
        ("duration_ms", "REAL"),
        ("retry_count", "INTEGER"),
        ("tokens_used", "INTEGER"),
        ("tool_calls", "INTEGER"),
    )
    for column, decl in migrations:
        if column not in existing:
            conn.execute(f"ALTER TABLE task ADD COLUMN {column} {decl}")


def latency_p95(conn: sqlite3.Connection, task_type: str) -> Optional[float]:
    rows = [
        r[0]
        for r in conn.execute(
            "SELECT latency_ms FROM task WHERE task_type = ? AND latency_ms IS NOT NULL",
            (task_type,),
        )
    ]
    if len(rows) < 2:
        return None
    return statistics.quantiles(rows, n=20)[18]


def token_median(conn: sqlite3.Connection, task_type: str) -> Optional[float]:
    rows = [
       