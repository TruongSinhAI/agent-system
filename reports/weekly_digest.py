```python
#!/usr/bin/env python3
"""
weekly_digest.py — Weekly digest generator.

Aggregates, for the ISO week being reported:
  1. Task volume trend (per-day counts + week-over-week delta)
  2. Success rate
  3. Near-miss list
  4. KB growth / hit-rate
  5. Top 5 task signatures by volume, with median duration
  6. Ranked list of the 3 highest-cost signatures (duration x tokens)

Writes:  reports/weekly/YYYY-WW.md
Prints:  a 5-line summary to stdout
Registers itself as a scheduled job alongside the existing daily report.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

REPO_ROOT = Path(os.environ.get("REPO_ROOT", Path(__file__).resolve().parents[1]))
DATA_DIR = REPO_ROOT / "data"
TASKS_JSONL = DATA_DIR / "tasks.jsonl"
KB_EVENTS_JSONL = DATA_DIR / "kb_events.jsonl"
REPORTS_DIR = REPO_ROOT / "reports"
WEEKLY_DIR = REPORTS_DIR / "weekly"
JOBS_FILE = DATA_DIR / "jobs.json"

NEAR_MISS_THRESHOLD = 0.85          # success_score below this == near miss
TOP_SIGNATURES = 5
TOP_COST_SIGNATURES = 3
DAYS_IN_WEEK = 7

# Scheduled-job definition. The daily report job is preserved verbatim and the
# weekly digest is appended alongside it.
SCHEDULED_JOBS: List[Dict[str, Any]] = [
    {
        "id": "daily_report",
        "script": "tools/daily_report.py",
        "schedule": "0 7 * * *",          # 07:00 daily
        "output": "reports/daily/YYYY-MM-DD.md",
        "enabled": True,
    },
    {
        "id": "weekly_digest",
        "script": "tools/weekly_digest.py",
        "schedule": "0 8 * * 1",          # 08:00 every Monday
        "output": "reports/weekly/YYYY-WW.md",
        "enabled": True,
        "args": ["--week", "previous"],
    },
]


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------

@dataclass
class Task:
    ts: datetime
    signature: str
    duration_s: float
    tokens: int
    ok: bool
    score: float = 1.0
    note: str = ""

    @property
    def cost(self) -> float:
        return self.duration_s * max(self.tokens, 0)


@dataclass
class KbEvent:
    ts: datetime
    kind: str          # "add" | "hit" | "miss"
    key: str = ""


@dataclass
class WeekStats:
    iso_year: int
    iso_week: int
    start: date
    end: date
    per_day: List[int] = field(default_factory=lambda: [0] * DAYS_IN_WEEK)
    total: int = 0
    ok: int = 0
    near_misses: List[Task] = field(default_factory=list)
    sig_volume: Counter = field(default_factory=Counter)
    sig_durations: Dict[str, List[float]] = field(default_factory=lambda: defaultdict(list))
    sig_cost: Counter = field(default_factory=Counter)
    kb_added: int = 0
    kb_hits: int = 0
    kb_misses: int = 0
    kb_total_before: int = 0
    prev_total: int = 0


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------

def _parse_ts(raw: Any) -> datetime:
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(raw, tz=timezone.utc)
    dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_tasks(path: Path = TASKS_JSONL) -> List[Task]:
    if not path.exists():
        return []
    out: List[Task] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            out.append(
                Task(
                    ts=_parse_ts(rec.get("ts") or rec.get("timestamp") or 0),
                    signature=str(rec.get("signature") or rec.get("task") or "unknown"),
                    duration_s=float(rec.get("duration_s") or rec.get("duration") or 0.0),
                    tokens=int(rec.get("tokens") or rec.get("token_count") or 0),
                    ok=bool(rec.get("ok", rec.get("success", False))),
                    score=float(rec.get("score", 1.0)),
                    note=str(rec.get("note", "")),
                )
            )
    return out


def load_kb_events(path: Path = KB_EVENTS_JSONL) -> List[KbEvent]:
    if not path.exists():
        return []
    out: List[KbEvent] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            out.append(
                KbEvent(
                    ts=_parse_ts(rec.get("ts") or rec.get("timestamp") or 0),
                    kind=str(rec.get("kind") or rec.get("type") or "hit"),
                    key=str(rec.get("key", "")),
                )
            )
    return out


# --------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------

def _week_bounds(anchor: date) -> Tuple[date, date]:
    start = anchor - timedelta(days=anchor.isoweekday() - 1)
    return start, start + timedelta(days=DAYS_IN_WEEK - 1)


def resolve_week(week_arg: str, today: date) -> Tuple[date, date]:
    if week_arg == "current":
        return _week_bounds(today)
    if week_arg == "previous":
        return _week_bounds(today - timedelta(days=7))
    if week_arg.startswith("W"):                 # e.g. W2024-07
        year, wk = week_arg[1:].split("-")
        anchor = date(int(year), 1, 1)
        for _ in range(int(wk) - 1):
            anchor += timedelta(days=7)
        return _week_bounds(anchor)
    raise SystemExit(f"unknown --week value: {week_arg!r}")


def aggregate(
    tasks: Sequence[Task],
    kb: Sequence[KbEvent],
    start: date,
    end: date,
) -> WeekStats:
    iso = start.isocalendar()
    st = WeekStats(iso_year=iso[0], iso_week=iso[1], start=start, end=end)
    prev_start = start - timedelta(days=DAYS_IN_WEEK)
    prev_end = start - timedelta(days=1)

    for t in tasks:
        d = t.ts.date()
        if start <= d <= end:
            st.per_day[d - start] += 1
            st.total += 1
            if t.ok:
                st.ok += 1
            if not t.ok or t.score