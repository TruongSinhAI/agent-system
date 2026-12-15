```python
#!/usr/bin/env python3
"""
weekly_digest.py — weekly operations digest generator.

Emits docs/reports/YYYY-WW.md for the ISO week being digested, containing:

  * task volume and trend vs. the prior week
  * near-miss rate and the top-3 near-miss causes
  * p50 / p95 latency
  * token cost per task
  * KB growth (new entries, promotions, coverage %)
  * a "top 5 repeated task types" table with the winning strategy per type

Also exposes:
  * a cron schedule (Monday 06:00) via `--install-cron` / `--cron-line`
  * a `--dry-run` flag that renders to stdout and writes nothing
  * a dashboard widget slot (`render_widget`) that renders the last four
    weeks as sparklines.

Usage:
    python scripts/weekly_digest.py                 # digest current week
    python scripts/weekly_digest.py --week 2024-W07 # digest a specific week
    python scripts/weekly_digest.py --dry-run       # print, write nothing
    python scripts/weekly_digest.py --install-cron  # Monday 06:00
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from string import Template
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[1]
REPORTS_DIR = REPO_ROOT / "docs" / "reports"
DATA_DIR = REPO_ROOT / "data"
TASKS_CSV = DATA_DIR / "tasks.csv"
KB_DIR = DATA_DIR / "kb"
KB_INDEX = DATA_DIR / "kb_index.json"
WIDGET_SLOT = REPO_ROOT / "dashboard" / "widgets" / "weekly_digest.slot"

# Cron: Monday 06:00 server time.
CRON_SCHEDULE = "0 6 * * 1"
CRON_COMMAND = f"cd {REPO_ROOT} && {sys.executable} scripts/weekly_digest.py"

SPARKLINE_RAMP = " .:-=+*#%"

TOP_N_TASK_TYPES = 5
TOP_N_CAUSES = 3


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass
class TaskRecord:
    task_id: str
    task_type: str
    strategy: str
    started_at: datetime
    latency_s: float
    tokens: int
    near_miss: bool = False
    near_miss_cause: str = ""


@dataclass
class WeekStats:
    week: str
    task_count: int = 0
    near_misses: int = 0
    near_miss_causes: Dict[str, int] = field(default_factory=dict)
    latencies: List[float] = field(default_factory=list)
    tokens: int = 0
    task_types: Dict[str, Dict[str, int]] = field(default_factory=dict)
    strategy_wins: Dict[str, Dict[str, int]] = field(default_factory=dict)
    kb_new_entries: int = 0
    kb_promotions: int = 0
    kb_total_entries: int = 0
    kb_covered_entries: int = 0

    # --- derived metrics -------------------------------------------------
    @property
    def near_miss_rate(self) -> float:
        if not self.task_count:
            return 0.0
        return self.near_misses / self.task_count

    @property
    def p50_latency(self) -> float:
        return _percentile(self.latencies, 50)

    @property
    def p95_latency(self) -> float:
        return _percentile(self.latencies, 95)

    @property
    def tokens_per_task(self) -> float:
        if not self.task_count:
            return 0.0
        return self.tokens / self.task_count

    @property
    def kb_coverage(self) -> float:
        if not self.kb_total_entries:
            return 0.0
        return self.kb_covered_entries / self.kb_total_entries

    def top_causes(self, n: int = TOP_N_CAUSES) -> List[Tuple[str, int]]:
        ranked = sorted(
            self.near_miss_causes.items(), key=lambda kv: (-kv[1], kv[0])
        )
        return ranked[:n]

    def top_task_types(self, n: int = TOP_N_TASK_TYPES) -> List[Tuple[str, int]]:
        ranked = sorted(
            self.task_types.items(), key=lambda kv: (-kv[1][0], kv[0])
        )
        return [(t, c[0]) for t, c in ranked[:n]]

    def winning_strategy(self, task_type: str) -> Tuple[str, int]:
        per_strategy = self.strategy_wins.get(task_type, {})
        if not per_strategy:
            return ("—", 0)
        best = max(per_strategy.items(), key=lambda kv: (kv[1], kv[0]))
        return best


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------


def _parse_ts(value: str) -> datetime:
    value = value.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_tasks(path: Path = TASKS_CSV) -> List[TaskRecord]:
    if not path.exists():
        return []
    records: List[TaskRecord] = []
    with path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            records.append(
                TaskRecord(
                    task_id=row.get("task_id", ""),
                    task_type=row.get("task_type", "unknown"),
                    strategy=row.get("strategy", "—"),
                    started_at=_parse_ts(row["started_at"]),
                    latency_s=float(row.get("latency_s") or 0.0),
                    tokens=int(row.get("tokens") or 0),
                    near_miss=str(row.get("near_miss", "")).lower()
                    in {"1", "true", "yes"},
                    near_miss_cause=(row.get("near_miss_cause") or "").strip(),
                )
            )
    return records


def iso_week_of(d: date) -> str:
    year, week, _ = d.isocalendar()
    return f"{year}-W{week:02d}"


def week_bounds(week: str) -> Tuple[date, date]:
    """Return (monday, sunday) for an ISO week label like '2024-W07'."""
    year, num = week.split("-W")
    monday = date.fromisocalendar(int(year), int(num), 1)
    return monday, monday + timedelta(days=6)


def prior_week(week: str) -> str:
    monday, _ = week_bounds(week)
    return iso_week_of(monday - timedelta(days=7))


def bucket_by_week(tasks: Sequence[TaskRecord]) -> Dict[str, List[TaskRecord]]:
    buckets: Dict[str, List[TaskRecord]] = {}
    for t in tasks:
        buckets.setdefault(iso_week_of(t.started_at.date()), []).append(t)
    return buckets


def load_kb_stats(path: Path = KB_INDEX) -> Tuple[int, int, int]:
    """Return (total_entries, covered_entries, promotions) for the KB."""
    if not path.exists():
        return (0, 0, 0)
    payload = json.loads(path.read_text(encoding="utf-8"))
    entries = payload.get("entries", [])
    total = len(entries)
    covered = sum(1 for e in entries if e.get("covered"))
    promotions = sum(1 for e in entries if e.get("promoted"))
    return (total, covered, promotions)


# --------------------------------------------------------------------------
