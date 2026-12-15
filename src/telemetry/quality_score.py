"""Graded outcome scorer for telemetry tasks.

Runs post-task, computes a 0-100 quality score plus a `near_miss` boolean and
persists both to `src/telemetry/store.db` in a `task_quality` table. Also adds
`quality_score`, `near_miss`, and `recovery_count` columns to the existing
`task` schema. Any task with `quality_score < 70` is flagged as a candidate for
the failure-review pipeline even when `status == 'success'`.

Signals:
  (a) retries / self-corrections within the task
  (b) tool calls that returned an error but were recovered from
  (c) output length / verification failures
  (d) latency > p95 for that task_type
  (e) token spend > 2x the task_type median
"""

from __future__ import annotations

import sqlite3
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional, Sequence

DB_PATH = Path(__file__).resolve().parent / "store.db"

# Weights for the five signals; normalized so the max penalty is 100.
WEIGHT_RETRY = 18.0
WEIGHT_RECOVERY = 14.0
WEIGHT_VERIFICATION = 22.0
WEIGHT_LATENCY = 20.0
WEIGHT_TOKENS = 26.0

NEAR_MISS_THRESHOLD = 85
FAILURE_REVIEW_THRESHOLD = 70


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
    metadata: dict = field(default_factory=dict)


@dataclass
class QualityResult:
    task_id: str
    quality_score: float
    near_miss: bool
    recovery_count: int
    failure_review_candidate: bool
    signals: dict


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

    existing = {
        row[1] for row in conn.execute("PRAGMA table_info(task)").fetchall()
    }
    migrations = (
        ("quality_score", "REAL"),
        ("near_miss", "INTEGER"),
        ("recovery_count", "INTEGER"),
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
        r[0]
        for r in conn.execute(
            "SELECT token_spend FROM task WHERE task_type = ? AND token_spend IS NOT NULL",
            (task_type,),
        )
    ]
    if not rows:
        return None
    return statistics.median(rows)


def score_task(
    record: TaskRecord,
    p95: Optional[float] = None,
    median_tokens: Optional[float] = None,
) -> QualityResult:
    recovery_count = record.recovered_tool_errors

    retry_penalty = min(1.0, record.retries / 3.0) * WEIGHT_RETRY
    correction_penalty = min(1.0, record.self_corrections / 3.0) * (WEIGHT_RETRY / 2.0)
    recovery_penalty = min(1.0, recovery_count / 3.0) * WEIGHT_RECOVERY

    verification_penalty = 0.0
    if record.verification_failed:
        verification_penalty += WEIGHT_VERIFICATION * 0.6
    if (
        record.output_length is not None
        and record.expected_length is not None
        and record.output_length < record.expected_length * 0.5
    ):
        verification_penalty += WEIGHT_VERIFICATION * 0.4
    verification_penalty = min(WEIGHT_VERIFICATION, verification_penalty)

    latency_penalty = 0.0
    if p95 is not None and p95 > 0 and record.latency_ms > p95:
        latency_penalty = WEIGHT_LATENCY

    token_penalty = 0.0
    if median_tokens and median_tokens > 0 and record.token_spend > 2 * median_tokens:
        token_penalty = WEIGHT_TOKENS

    penalty = (
        retry_penalty
        + correction_penalty
        + recovery_penalty
        + verification_penalty
        + latency_penalty
        + token_penalty
    )
    quality_score = round(max(0.0, min(100.0, 100.0 - penalty)), 2)

    return QualityResult(
        task_id=record.task_id,
        quality_score=quality_score,
        near_miss=quality_score < NEAR_MISS_THRESHOLD,
        recovery_count=recovery_count,
        failure_review_candidate=quality_score < FAILURE_REVIEW_THRESHOLD,
        signals={
            "retries": record.retries,
            "self_corrections": record.self_corrections,
            "recovered_tool_errors": recovery_count,
            "verification_failed": bool(record.verification_failed),
            "latency_ms": record.latency_ms,
            "latency_p95": p95,
            "token_spend": record.token_spend,
            "token_median": median_tokens,
            "penalties": {
                "retry": round(retry_penalty, 2),
                "recovery": round(recovery_penalty, 2),
                "verification": round(verification_penalty, 2),
                "latency": round(latency_penalty, 2),
                "tokens": round(token_penalty, 2),
            },
        },
    )


def persist_result(conn: sqlite3.Connection, result: QualityResult) -> None:
    conn.execute(
        """
        INSERT INTO task_quality (
            task_id, task_type, quality_score, near_miss, recovery_count,
            failure_review_candidate, retry_count, recovered_tool_errors,
            verification_failed, latency_ms, latency_p95, token_spend, token_median
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(task_id) DO UPDATE SET
            quality_score = excluded.quality_score,
            near_miss = excluded.near_miss,
            recovery_count = excluded.recovery_count,
            failure_review_candidate = excluded.failure_review_candidate,
            retry_count = excluded.retry_count,
            recovered_tool_errors = excluded.recovered_tool_errors,
            verification_failed = excluded.verification_failed,
            latency_ms = excluded.latency_ms,
            latency_p95 = excluded.latency_p95,
            token_spend = excluded.token_spend,
            token_median = excluded.token_median,
            scored_at = datetime('now')
        """,
       