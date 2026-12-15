```python
"""
dashboard/widgets/system_health.py

'System Health' widget row.

Renders four tiles alongside the pre-existing success-rate tile:

  1. Tasks/hour sparkline over the last 24h
  2. p50 / p95 task latency (ms)
  3. Estimated cost per task + daily total
  4. Knowledge-base growth: entries added in the last 7 days, total entries,
     and retrieval hit rate (tasks that used a KB entry / total tasks)

All four tiles read from the new `task_metrics` table, which is appended on
every run by `record_task_metrics()` below.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any, Iterable, Sequence

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

TASK_METRICS_DDL = """
CREATE TABLE IF NOT EXISTS task_metrics (
    task_id         TEXT PRIMARY KEY,
    started_at      TEXT NOT NULL,          -- ISO-8601 UTC
    ended_at        TEXT NOT NULL,          -- ISO-8601 UTC
    cost            REAL NOT NULL DEFAULT 0,-- estimated USD
    kb_entries_used INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS ix_task_metrics_started_at ON task_metrics (started_at);

CREATE TABLE IF NOT EXISTS kb_entries (
    entry_id   TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_kb_entries_created_at ON kb_entries (created_at);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(TASK_METRICS_DDL)
    conn.commit()


# ---------------------------------------------------------------------------
# Append-on-every-run
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TaskMetrics:
    task_id: str
    started_at: datetime
    ended_at: datetime
    cost: float
    kb_entries_used: int


def record_task_metrics(conn: sqlite3.Connection, metrics: TaskMetrics) -> None:
    """Append one row per run. Called at the end of every task execution."""
    conn.execute(
        """
        INSERT INTO task_metrics (task_id, started_at, ended_at, cost, kb_entries_used)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(task_id) DO UPDATE SET
            started_at     = excluded.started_at,
            ended_at       = excluded.ended_at,
            cost           = excluded.cost,
            kb_entries_used = excluded.kb_entries_used
        """,
        (
            metrics.task_id,
            metrics.started_at.astimezone(timezone.utc).isoformat(),
            metrics.ended_at.astimezone(timezone.utc).isoformat(),
            float(metrics.cost),
            int(metrics.kb_entries_used),
        ),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------

def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def tasks_per_hour(conn: sqlite3.Connection, now: datetime) -> list[int]:
    """24 hourly buckets, oldest first. Bucket 0 = now-24h .. now-23h."""
    start = now - timedelta(hours=24)
    rows = conn.execute(
        """
        SELECT started_at FROM task_metrics WHERE started_at >= ?
        """,
        (_iso(start),),
    ).fetchall()

    buckets = [0] * 24
    for (started_at,) in rows:
        ts = datetime.fromisoformat(started_at)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        hours_ago = (now - ts).total_seconds() / 3600.0
        idx = 23 - int(hours_ago)          # most recent hour -> last bucket
        if 0 <= idx < 24:
            buckets[idx] += 1
    return buckets


def latency_percentiles(conn: sqlite3.Connection, now: datetime) -> tuple[float, float]:
    """(p50, p95) task latency in milliseconds over the last 24h."""
    start = now - timedelta(hours=24)
    rows = conn.execute(
        """
        SELECT (julianday(ended_at) - julianday(started_at)) * 86400000.0 AS ms
        FROM task_metrics
        WHERE started_at >= ? AND ended_at >= started_at
        """,
        (_iso(start),),
    ).fetchall()
    samples = sorted(r[0] for r in rows)
    if not samples:
        return 0.0, 0.0
    return _percentile(samples, 0.50), _percentile(samples, 0.95)


def _percentile(sorted_samples: Sequence[float], q: float) -> float:
    """Nearest-rank percentile on an already-sorted sequence."""
    if not sorted_samples:
        return 0.0
    idx = max(0, min(len(sorted_samples) - 1, int(round(q * (len(sorted_samples) - 1)))))
    return float(sorted_samples[idx])


def cost_summary(conn: sqlite3.Connection, now: datetime) -> tuple[float, float]:
    """(cost_per_task, cost_today) in USD. 'Today' = last 24h window."""
    start = now - timedelta(hours=24)
    total, count = conn.execute(
        """
        SELECT COALESCE(SUM(cost), 0.0), COUNT(*)
        FROM task_metrics
        WHERE started_at >= ?
        """,
        (_iso(start),),
    ).fetchone()
    count = int(count or 0)
    cost_per_task = (float(total) / count) if count else 0.0
    return cost_per_task, float(total)


def kb_growth(conn: sqlite3.Connection, now: datetime) -> tuple[int, int, float]:
    """(entries_added_last_7_days, total_entries, retrieval_hit_rate)."""
    week_ago = now - timedelta(days=7)
    added_7d = conn.execute(
        "SELECT COUNT(*) FROM kb_entries WHERE created_at >= ?",
        (_iso(week_ago),),
    ).fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM kb_entries").fetchone()[0]

    tasks_total, tasks_with_kb = conn.execute(
        """
        SELECT COUNT(*),
               COALESCE(SUM(CASE WHEN kb_entries_used > 0 THEN 1 ELSE 0 END), 0)
        FROM task_metrics
        """
    ).fetchone()
    tasks_total = int(tasks_total or 0)
    hit_rate = (int(tasks_with_kb) / tasks_total) if tasks_total else 0.0
    return int(added_7d), int(total), hit_rate


# ---------------------------------------------------------------------------
# Widget row
# ---------------------------------------------------------------------------

SPARKLINE_RAMP = " .:-=+*#%@"


def sparkline(values: Iterable[int]) -> str:
    vals = list(values)
    if not vals:
        return ""
    peak = max(vals) or 1
    return "".join(
        SPARKLINE_RAMP[min(len(SPARKLINE_RAMP) - 1, int(v / peak * (len(SPARKLINE_RAMP) - 1)))]
        for v in vals
    )


@dataclass(frozen=True)
class Tile:
    key: str
    title: str
    value: str
    detail: str = ""


def system_health_row(conn: sqlite3.Connection, now: datetime | None = None) -> list[Tile]:
    """The four System Health tiles, rendered left-to-right."""
    now = now or datetime.now(timezone.utc)

    hourly = tasks_per_hour(conn, now)
    p50, p95 = latency_percentiles(conn, now)
    cost_per_task, cost_today = cost_summary(conn, now)
    added_7d, kb_total, hit_rate = kb_growth(conn, now)

    return [
        Tile(
            key="tasks_per_hour_24h",
            title="Tasks / hour (24h)",
            value=sparkline(hourly),
            detail=f"peak {max(hourly)}/h · total {sum(hourly)}",
        ),
        Tile(
            key="task_latency",
            title="