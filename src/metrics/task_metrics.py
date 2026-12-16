"""Task metrics: record schema, JSONL persistence, rollups, CLI, dashboard widget."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

METRICS_DIR = Path(os.environ.get("METRICS_DIR", "metrics"))
TASKS_PATH = METRICS_DIR / "tasks.jsonl"

# ---------------------------------------------------------------------------
# Task record schema
# ---------------------------------------------------------------------------


@dataclass
class TaskRecord:
    """A single task execution record.

    Base fields (id, ts, status, ...) are unchanged; the following are added:
    duration_ms, tokens_in, tokens_out, tool_call_count, retries, cost_usd.
    """

    id: str
    ts: str
    status: str
    model: str = ""
    duration_ms: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    tool_call_count: int = 0
    retries: int = 0
    cost_usd: float = 0.0
    tags: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "TaskRecord":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in raw.items() if k in known})


SCHEMA_FIELDS: tuple = tuple(f.name for f in fields(TaskRecord))

SUCCESS_STATUSES = frozenset({"ok", "success", "done"})


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _day_of(ts: str) -> str:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).date().isoformat()
    except (ValueError, AttributeError):
        return str(ts)[:10]


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def append_task(record: TaskRecord) -> Path:
    METRICS_DIR.mkdir(parents=True, exist_ok=True)
    with TASKS_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record.to_dict(), sort_keys=True) + "\n")
    return TASKS_PATH


def load_tasks(since: Optional[date] = None) -> List[TaskRecord]:
    if not TASKS_PATH.exists():
        return []
    out: List[TaskRecord] = []
    with TASKS_PATH.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            rec = TaskRecord.from_dict(raw)
            if since is not None and _day_of(rec.ts) < since.isoformat():
                continue
            out.append(rec)
    return out


# ---------------------------------------------------------------------------
# Rollups
# ---------------------------------------------------------------------------


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(ordered[int(pos)])
    frac = pos - lo
    return float(ordered[lo] * (1 - frac) + ordered[hi] * frac)


def daily_rollup(
    days: int = 30,
    *,
    today: Optional[date] = None,
    tasks: Optional[Iterable[TaskRecord]] = None,
) -> List[Dict[str, Any]]:
    """Per-day p50/p95 duration, mean cost, mean tool calls, success rate.

    Covers the last `days` days inclusive of today; days with no records are
    reported with zeroed metrics and a 0.0 success rate.
    """
    today = today or datetime.now(timezone.utc).date()
    start = today - timedelta(days=days - 1)

    records = list(tasks) if tasks is not None else load_tasks(since=start)
    buckets: Dict[str, List[TaskRecord]] = {
        (start + timedelta(days=i)).isoformat(): [] for i in range(days)
    }
    for rec in records:
        day = _day_of(rec.ts)
        if day in buckets:
            buckets[day].append(rec)

    rows: List[Dict[str, Any]] = []
    for day in sorted(buckets):
        recs = buckets[day]
        durations = [float(r.duration_ms) for r in recs]
        costs = [float(r.cost_usd) for r in recs]
        tools = [float(r.tool_call_count) for r in recs]
        n = len(recs)
        successes = sum(1 for r in recs if r.status in SUCCESS_STATUSES)
        rows.append(
            {
                "day": day,
                "tasks": n,
                "p50_duration_ms": round(_percentile(durations, 50), 2),
                "p95_duration_ms": round(_percentile(durations, 95), 2),
                "mean_cost_usd": round(sum(costs) / n, 6) if n else 0.0,
                "mean_tool_calls": round(sum(tools) / n, 3) if n else 0.0,
                "success_rate": round(successes / n, 4) if n else 0.0,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _fmt_row(row: Mapping[str, Any]) -> str:
    return (
        f"{row['day']}  "
        f"{row['tasks']:>6}  "
        f"{row['p50_duration_ms']:>12.1f}  "
        f"{row['p95_duration_ms']:>12.1f}  "
        f"{row['mean_cost_usd']:>10.4f}  "
        f"{row['mean_tool_calls']:>8.2f}  "
        f"{row['success_rate'] * 100:>9.1f}%"
    )


HEADER = (
    f"{'day':<10}  {'tasks':>6}  {'p50_ms':>12}  {'p95_ms':>12}  "
    f"{'cost$':>10}  {'tools':>8}  {'success':>10}"
)


def cmd_report(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="report", description="Daily task metrics rollup.")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of a table.")