```python
#!/usr/bin/env python3
"""
retrospect — nightly telemetry retrospective.

Reads the last N days (default 24h) of telemetry, groups tasks by task_type,
flags outliers, writes a markdown digest to reports/retro-YYYY-MM-DD.md and
prints a one-line summary to stdout.

Usage:
    retrospect [--days N] [--task-type X] [--json] [--since ISO8601]
               [--telemetry PATH] [--out-dir DIR] [--quiet] [--dry-run]

Cron (nightly, 02:15):
    15 2 * * *  cd /srv/agent && ./retrospect.py --days 1 >> /var/log/retro.log 2>&1
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_TELEMETRY = os.environ.get(
    "RETRO_TELEMETRY", "/var/lib/agent/telemetry/tasks.jsonl"
)
DEFAULT_OUT_DIR = os.environ.get("RETRO_OUT_DIR", "reports")
DEFAULT_DAYS = 1
TOP_N_ANOMALIES = 5
DURATION_RATIO = 3.0   # p95 duration > 3x median
COST_RATIO = 2.0       # cost > 2x median
MIN_SAMPLES = 3        # below this, medians are unstable -> skip ratio tests

# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #


@dataclass
class Task:
    task_id: str
    task_type: str
    started_at: datetime
    duration_s: float
    retry_count: int
    cost: float
    model: str = ""
    status: str = ""
    raw: dict = field(default_factory=dict)

    @property
    def ts(self) -> str:
        return self.started_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Anomaly:
    task: Task
    reasons: list[str]
    score: float

    def as_dict(self) -> dict:
        return {
            "task_id": self.task.task_id,
            "task_type": self.task.task_type,
            "started_at": self.task.ts,
            "duration_s": round(self.task.duration_s, 3),
            "retry_count": self.task.retry_count,
            "cost": round(self.task.cost, 6),
            "model": self.task.model,
            "status": self.task.status,
            "reasons": self.reasons,
            "score": round(self.score, 3),
        }


@dataclass
class GroupStats:
    task_type: str
    n: int
    median_duration: float
    p95_duration: float
    median_cost: float
    total_cost: float
    retries: int
    retry_rate: float
    anomalies: int = 0


# --------------------------------------------------------------------------- #
# Ingest
# --------------------------------------------------------------------------- #


def parse_ts(value: Any) -> datetime:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    s = str(value).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        raise ValueError(f"unparseable timestamp: {value!r}")
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iter_telemetry(path: Path) -> Iterator[dict]:
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"warn: {path}:{lineno}: bad json ({exc})", file=sys.stderr)


def load_tasks(
    path: Path, cutoff: datetime, task_type: str | None
) -> tuple[list[Task], int]:
    tasks: list[Task] = []
    skipped = 0
    for rec in iter_telemetry(path):
        try:
            started = parse_ts(rec.get("started_at") or rec.get("ts"))
        except (ValueError, TypeError):
            skipped += 1
            continue
        if started < cutoff:
            continue
        tt = rec.get("task_type") or rec.get("type") or "unknown"
        if task_type and tt != task_type:
            continue
        tasks.append(
            Task(
                task_id=str(rec.get("task_id") or rec.get("id") or f"anon-{len(tasks)}"),
                task_type=tt,
                started_at=started,
                duration_s=float(rec.get("duration_s") or rec.get("duration") or 0.0),
                retry_count=int(rec.get("retry_count") or rec.get("retries") or 0),
                cost=float(rec.get("cost") or rec.get("cost_usd") or 0.0),
                model=str(rec.get("model") or ""),
                status=str(rec.get("status") or ""),
                raw=rec,
            )
        )
    return tasks, skipped


# --------------------------------------------------------------------------- #
# Analysis
# --------------------------------------------------------------------------- #


def p95(values: list[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    idx = 0.95 * (len(s) - 1)
    lo, hi = int(idx), min(int(idx) + 1, len(s) - 1)
    frac = idx - lo
    return s[lo] * (1 - frac) + s[hi] * frac


def group_by_type(tasks: Iterable[Task]) -> dict[str, list[Task]]:
    out: dict[str, list[Task]] = defaultdict(list)
    for t in tasks:
        out[t.task_type].append(t)
    return out


def analyse(tasks: list[Task]) -> tuple[list[GroupStats], list[Anomaly]]:
    groups: list[GroupStats] = []
    anomalies: list[Anomaly] = []

    for tt, rows in sorted(group_by_type(tasks).items()):
        durs = [r.duration_s for r in rows]
        costs = [r.cost for r in rows]
        med_d = statistics.median(durs) if durs else 0.0
        med_c = statistics.median(costs) if costs else 0.0
        p95_d = p95(durs)
        retries = sum(r.retry_count for r in rows)

        gs = GroupStats(
            task_type=tt,
            n=len(rows),
            median_duration=med_d,
            p95_duration=p95_d,
            median_cost=med_c,
            total_cost=sum(costs),
            retries=retries,
            retry_rate=(retries / len(rows)) if rows else 0.0,
        )

        stable = len(rows) >= MIN_SAMPLES
        for r in rows:
            reasons: list[str] = []
            score = 0.0

            if stable and med_d > 0 and p95_d > DURATION_RATIO * med_d and r.duration_s >= p95_d:
                reasons.append(f"p95 duration {r.duration_s:.1f}s > {DURATION_RATIO:g}x median {med_d:.1f}s")
                score += 2.0

            if r.retry_count > 0:
                reasons.append(f"retry_count={r.retry_count}")
                score += 1.0 * r.retry_count

            if stable and med_c > 0 and r.cost > COST_RATIO * med_c:
                reasons.append(f"cost ${r.cost:.4f} > {COST_RATIO:g}x median ${med_c:.4f}")
                score += 1.5

            if reasons:
                gs.anomalies += 1
                anomalies.append(Anomaly(task=r, reasons=reasons, score=score))

        groups.append(gs)

    anomalies.sort(key=lambda