```python
"""Cost & Latency Ledger — dashboard widget, storage, and daily report export.

Adds:
  * `task_metrics` table (task_id, task_type, tokens_in, tokens_out,
    latency_ms, retries, kb_entries_used)
  * Dashboard widget with three panels:
      1. p50/p95 latency per task_type (time series)
      2. token cost per task_type with a 7-day trend arrow
      3. KB reuse rate = tasks with >=1 knowledge entry / total tasks
  * `--report daily` flag appending the same panels to reports/daily/<date>.md
"""

from __future__ import annotations

import argparse
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

DB_PATH = Path("cost_ledger.db")
REPORT_DIR = Path("reports/daily")
TREND_WINDOW_DAYS = 7

SCHEMA = """
CREATE TABLE IF NOT EXISTS task_metrics (
    task_id          TEXT PRIMARY KEY,
    task_type        TEXT NOT NULL,
    tokens_in        INTEGER NOT NULL DEFAULT 0,
    tokens_out       INTEGER NOT NULL DEFAULT 0,
    latency_ms       INTEGER NOT NULL DEFAULT 0,
    retries          INTEGER NOT NULL DEFAULT 0,
    kb_entries_used  INTEGER NOT NULL DEFAULT 0,
    recorded_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_task_metrics_type_time
    ON task_metrics (task_type, recorded_at);
"""


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class TaskMetric:
    task_id: str
    task_type: str
    tokens_in: int
    tokens_out: int
    latency_ms: int
    retries: int
    kb_entries_used: int
    recorded_at: datetime


def connect(db_path: Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def record(conn: sqlite3.Connection, metric: TaskMetric) -> None:
    conn.execute(
        """
        INSERT INTO task_metrics
            (task_id, task_type, tokens_in, tokens_out, latency_ms,
             retries, kb_entries_used, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(task_id) DO UPDATE SET
            task_type=excluded.task_type,
            tokens_in=excluded.tokens_in,
            tokens_out=excluded.tokens_out,
            latency_ms=excluded.latency_ms,
            retries=excluded.retries,
            kb_entries_used=excluded.kb_entries_used,
            recorded_at=excluded.recorded_at
        """,
        (
            metric.task_id,
            metric.task_type,
            metric.tokens_in,
            metric.tokens_out,
            metric.latency_ms,
            metric.retries,
            metric.kb_entries_used,
            metric.recorded_at.isoformat(),
        ),
    )
    conn.commit()


def fetch(conn: sqlite3.Connection, since: datetime) -> list[TaskMetric]:
    rows = conn.execute(
        "SELECT * FROM task_metrics WHERE recorded_at >= ? ORDER BY recorded_at",
        (since.isoformat(),),
    ).fetchall()
    return [
        TaskMetric(
            task_id=r["task_id"],
            task_type=r["task_type"],
            tokens_in=r["tokens_in"],
            tokens_out=r["tokens_out"],
            latency_ms=r["latency_ms"],
            retries=r["retries"],
            kb_entries_used=r["kb_entries_used"],
            recorded_at=datetime.fromisoformat(r["recorded_at"]),
        )
        for r in rows
    ]


# --------------------------------------------------------------------------- #
# Aggregation helpers
# --------------------------------------------------------------------------- #
def percentile(values: Sequence[int], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * pct
    low, high = int(pos), min(int(pos) + 1, len(ordered) - 1)
    frac = pos - low
    return ordered[low] * (1 - frac) + ordered[high] * frac


def day_of(ts: datetime) -> date:
    return ts.astimezone(timezone.utc).date()


def latency_series(
    metrics: Iterable[TaskMetric], days: int = 14
) -> dict[str, list[tuple[date, float, float]]]:
    """Panel 1 — p50/p95 latency per task_type, bucketed per day."""
    today = datetime.now(timezone.utc).date()
    buckets: dict[str, dict[date, list[int]]] = {}
    for m in metrics:
        if (today - day_of(m.recorded_at)).days > days:
            continue
        buckets.setdefault(m.task_type, {}).setdefault(day_of(m.recorded_at), []).append(
            m.latency_ms
        )
    out: dict[str, list[tuple[date, float, float]]] = {}
    for task_type, by_day in buckets.items():
        series = [
            (d, percentile(v, 0.50), percentile(v, 0.95))
            for d, v in sorted(by_day.items())
        ]
        out[task_type] = series
    return out


def token_cost_with_trend(
    metrics: Iterable[TaskMetric], today: date | None = None
) -> dict[str, dict]:
    """Panel 2 — token cost per task_type plus a 7-day trend arrow."""
    today = today or datetime.now(timezone.utc).date()
    totals: dict[str, int] = {}
    recent: dict[str, int] = {}
    prior: dict[str, int] = {}
    for m in metrics:
        age = (today - day_of(m.recorded_at)).days
        cost = m.tokens_in + m.tokens_out
        totals[m.task_type] = totals.get(m.task_type, 0) + cost
        if age < TREND_WINDOW_DAYS:
            recent[m.task_type] = recent.get(m.task_type, 0) + cost
        elif age < 2 * TREND_WINDOW_DAYS:
            prior[m.task_type] = prior.get(m.task_type, 0) + cost

    out: dict[str, dict] = {}
    for task_type, total in totals.items():
        cur, prev = recent.get(task_type, 0), prior.get(task_type, 0)
        if prev == 0:
            arrow = "→ flat" if cur == 0 else "↑ new"
            delta = None
        else:
            pct = (cur - prev) / prev * 100
            arrow = "↑" if pct > 2 else ("↓" if pct < -2 else "→")
            delta = f"{pct:+.1f}%"
        out[task_type] = {
            "total_tokens": total,
            "last_7d_tokens": cur,
            "prior_7d_tokens": prev,
            "trend": arrow,
            "trend_delta": delta,
        }
    return out


def kb_reuse_rate(metrics: Sequence[TaskMetric]) -> dict:
    """Panel 3 — tasks consuming >=1 knowledge entry / total tasks."""
    total = len(metrics)
    reused = sum(1 for m in metrics if m.kb_entries_used >= 1)
    rate = (reused / total) if total else 0.0
    return {"total": total, "reused": reused, "rate": rate}


# --------------------------------------------------------------------------- #
# Panels
# --------------------------------------------------------------------------- #
def render_panels(metrics: Sequence[TaskMetric]) -> list[str]:
    blocks: list[str] = []

    blocks.append("## Panel 1 — p50 / p95 latency by task_type (14-day series)")
    series = latency_series(metrics)
    if not series:
        blocks.append("_No latency data in window._")
    else:
        blocks.append("| task_type | date | p50_ms | p95_ms |")
        blocks.append("| --- | --- | ---: | ---: |")
        for task_type, points in sorted(series.items()):
            for d, p50, p95 in points:
                blocks.append(f"| {task_type} | {d} | {p50:.0