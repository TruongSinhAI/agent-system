```python
"""Task telemetry: rolling-window percentile tracking, per-task-type breakdowns,
slow-task inspection, and p90 regression warnings for the daily report.

Records, per task, `duration_ms`, `token_cost`, and `tool_calls_per_task` into a
rolling window. Exposes p50/p90/p99 overall and per task type, a `slow_tasks`
CLI command, and wires p90 regressions (>20% above the trailing 7-day p90 for
that task type) into the daily report as a warning.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_DB_PATH = os.environ.get("TASK_TELEMETRY_DB", "task_telemetry.db")
DEFAULT_WINDOW_DAYS = 30
REGRESSION_WINDOW_DAYS = 7
REGRESSION_THRESHOLD = 0.20  # 20% above trailing 7-day p90
METRICS = ("duration_ms", "token_cost", "tool_calls_per_task")


# --------------------------------------------------------------------------- #
# Percentile helpers
# --------------------------------------------------------------------------- #
def percentile(values: Sequence[float], pct: float) -> Optional[float]:
    """Linear-interpolation percentile. Returns None for an empty sequence."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(ordered[lo])
    frac = pos - lo
    return float(ordered[lo] * (1 - frac) + ordered[hi] * frac)


def summarize(values: Sequence[float]) -> Dict[str, Optional[float]]:
    if not values:
        return {"n": 0, "p50": None, "p90": None, "p99": None, "mean": None}
    return {
        "n": len(values),
        "p50": percentile(values, 50),
        "p90": percentile(values, 90),
        "p99": percentile(values, 99),
        "mean": sum(values) / len(values),
    }


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #
_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT    NOT NULL,
    task_type    TEXT    NOT NULL,
    metric       TEXT    NOT NULL,
    value        REAL    NOT NULL,
    recorded_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_task_events_type_metric_time
    ON task_events (task_type, metric, recorded_at);
CREATE INDEX IF NOT EXISTS idx_task_events_time ON task_events (recorded_at);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


class TelemetryStore:
    """Rolling-window store of per-task metric samples."""

    def __init__(self, path: str = DEFAULT_DB_PATH, window_days: int = DEFAULT_WINDOW_DAYS):
        self.path = path
        self.window_days = window_days
        self._conn = sqlite3.connect(path)
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # -- writes ----------------------------------------------------------- #
    def record(
        self,
        task_id: str,
        task_type: str,
        duration_ms: float,
        token_cost: float,
        tool_calls_per_task: float,
        at: Optional[datetime] = None,
    ) -> None:
        ts = _iso(at or datetime.now(timezone.utc))
        rows = [
            (task_id, task_type, "duration_ms", float(duration_ms), ts),
            (task_id, task_type, "token_cost", float(token_cost), ts),
            (task_id, task_type, "tool_calls_per_task", float(tool_calls_per_task), ts),
        ]
        self._conn.executemany(
            "INSERT INTO task_events (task_id, task_type, metric, value, recorded_at)"
            " VALUES (?,?,?,?,?)",
            rows,
        )
        self._conn.commit()

    def prune(self, now: Optional[datetime] = None) -> int:
        cutoff = _iso((now or datetime.now(timezone.utc)) - timedelta(days=self.window_days))
        cur = self._conn.execute("DELETE FROM task_events WHERE recorded_at < ?", (cutoff,))
        self._conn.commit()
        return cur.rowcount

    # -- reads ------------------------------------------------------------ #
    def _query(
        self,
        metric: str,
        task_type: Optional[str] = None,
        since: Optional[str] = None,
    ) -> List[float]:
        sql = "SELECT value FROM task_events WHERE metric = ?"
        params: List[object] = [metric]
        if task_type is not None:
            sql += " AND task_type = ?"
            params.append(task_type)
        if since is not None:
            sql += " AND recorded_at >= ?"
            params.append(since)
        return [float(r[0]) for r in self._conn.execute(sql, params)]

    def distribution(
        self,
        metric: str,
        task_type: Optional[str] = None,
        days: Optional[int] = None,
    ) -> Dict[str, Optional[float]]:
        since = None
        if days is not None:
            since = _iso(datetime.now(timezone.utc) - timedelta(days=days))
        return summarize(self._query(metric, task_type, since))

    def task_types(self) -> List[str]:
        rows = self._conn.execute("SELECT DISTINCT task_type FROM task_events ORDER BY 1")
        return [r[0] for r in rows]

    def trailing_p90(self, metric: str, task_type: str, days: int = REGRESSION_WINDOW_DAYS) -> Optional[float]:
        since = _iso(datetime.now(timezone.utc) - timedelta(days=days))
        return percentile(self._query(metric, task_type, since), 90)

    def close(self) -> None:
        self._conn.close()


# --------------------------------------------------------------------------- #
# Slow tasks
# --------------------------------------------------------------------------- #
@dataclass
class SlowTask:
    task_type: str
    p99: Optional[float]
    p90: Optional[float]
    p50: Optional[float]
    n: int
    metric: str = "duration_ms"


def slow_tasks(
    store: TelemetryStore,
    top: int = 20,
    metric: str = "duration_ms",
    days: Optional[int] = None,
) -> List[SlowTask]:
    """Highest-p99 task types, ranked descending."""
    out: List[SlowTask] = []
    for task_type in store.task_types():
        s = summarize(store._query(metric, task_type, _iso(
            datetime.now(timezone.utc) - timedelta(days=days)) if days else None))
        out.append(SlowTask(task_type, s["p99"], s["p90"], s["p50"], s["n"], metric))
    out.sort(key=lambda r: (r.p99 is None, -(r.p99 or 0.0)))
    return out[:top]


# --------------------------------------------------------------------------- #
# Regression detection + daily report
# --------------------------------------------------------------------------- #
@dataclass
class Regression:
    task_type: str
    metric: str
    current_p90: Optional[float]
    trailing_p90: Optional[float]
    delta_pct: float


def detect_regressions(
    store: TelemetryStore,
    threshold: float = REGRESSION_THRESHOLD,
    days: int = REGRESSION_WINDOW_DAYS,
) -> List[Regression]:
    """p90 regressions: current p90 more than `threshold` above trailing p90."""
    regressions: List[Regression] = []
    for task_type in store.task_types():
        for metric in METRICS:
            trailing = store.trailing_p90(metric, task_type, days)
            if not trailing:
                continue
            current =