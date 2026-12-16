```python
#!/usr/bin/env python3
"""Rolling daily metrics store + CLI.

Storage layout
--------------
metrics/daily/{YYYY-MM-DD}.jsonl   one JSON object per day (append-only, last write wins)

Row schema
----------
{
  "date": "YYYY-MM-DD",
  "tasks": int,
  "success_rate": float,            # percent, 0..100
  "failures": int,
  "latency_ms": {"p50": float, "p95": float, "p99": float},
  "cost_usd": float,
  "tokens_in": int,
  "tokens_out": int,
  "top_10_task_types": [[task_type, count], ...]   # at most 10, desc by count
}

CLI
---
  metrics seed                     write today's baseline snapshot (day 1) if absent
  metrics record --tasks N ...     append/replace today's row
  metrics report --days 30         trend table + delta vs previous period
  metrics alert --threshold success_rate<99     cron-friendly check (exit 1 on breach)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(os.environ.get("METRICS_ROOT", Path(__file__).resolve().parent))
DAILY_DIR = ROOT / "metrics" / "daily"

# Day 1 of the baseline.
BASELINE: Dict[str, object] = {
    "date": date.today().isoformat(),
    "tasks": 379,
    "success_rate": 100.0,
    "failures": 0,
    "latency_ms": {"p50": 0.0, "p95": 0.0, "p99": 0.0},
    "cost_usd": 0.0,
    "tokens_in": 0,
    "tokens_out": 0,
    "top_10_task_types": [],
}

METRICS: Sequence[str] = (
    "tasks",
    "success_rate",
    "failures",
    "p50",
    "p95",
    "p99",
    "cost_usd",
    "tokens_in",
    "tokens_out",
)


# --------------------------------------------------------------------------- store

def _path_for(day: str) -> Path:
    return DAILY_DIR / f"{day}.jsonl"


class MetricsStore:
    """Append-only JSONL store, one file per UTC day."""

    def __init__(self, root: Path = ROOT) -> None:
        self.root = root
        self.daily_dir = root / "metrics" / "daily"

    # -- writes ---------------------------------------------------------
    def write(self, row: Dict[str, object]) -> Path:
        self.daily_dir.mkdir(parents=True, exist_ok=True)
        path = _path_for(str(row["date"]))
        tmp = path.with_suffix(".jsonl.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
        tmp.replace(path)
        return path

    def append(self, row: Dict[str, object]) -> Path:
        """Append a row without replacing the file (raw event log)."""
        self.daily_dir.mkdir(parents=True, exist_ok=True)
        path = _path_for(str(row["date"]))
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
        return path

    # -- reads ----------------------------------------------------------
    def read(self, day: str) -> Optional[Dict[str, object]]:
        path = _path_for(day)
        if not path.exists():
            return None
        row = None
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    row = json.loads(line)  # last row wins
        return row

    def days(self, limit: Optional[int] = None) -> List[Dict[str, object]]:
        if not self.daily_dir.exists():
            return []
        out: List[Dict[str, object]] = []
        for path in sorted(self.daily_dir.glob("*.jsonl")):
            row = self.read(path.stem)
            if row is not None:
                out.append(row)
        out.sort(key=lambda r: str(r["date"]))
        return out[-limit:] if limit else out

    def window(self, days: int, end: Optional[str] = None) -> List[Dict[str, object]]:
        end_d = date.fromisoformat(end) if end else date.today()
        start_d = end_d - timedelta(days=days - 1)
        return [
            r
            for r in self.days()
            if start_d <= date.fromisoformat(str(r["date"])) <= end_d
        ]

    def previous_window(self, days: int, end: Optional[str] = None) -> List[Dict[str, object]]:
        end_d = date.fromisoformat(end) if end else date.today()
        prev_end = end_d - timedelta(days=days)
        prev_start = prev_end - timedelta(days=days - 1)
        return [
            r
            for r in self.days()
            if prev_start <= date.fromisoformat(str(r["date"])) <= prev_end
        ]


# --------------------------------------------------------------------------- helpers

def _num(row: Dict[str, object], key: str) -> float:
    if key in ("p50", "p95", "p99"):
        lat = row.get("latency_ms") or {}
        return float(lat.get(key, 0.0) or 0.0)
    val = row.get(key, 0)
    try:
        return float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _mean(rows: Iterable[Dict[str, object]], key: str) -> float:
    vals = [float(_num(r, key)) for r in rows]
    return sum(vals) / len(vals) if vals else 0.0


def _total(rows: Iterable[Dict[str, object]], key: str) -> float:
    return sum(float(_num(r, key)) for r in rows)


def _fmt(key: str, value: float) -> str:
    if key in ("tokens_in", "tokens_out", "tasks", "failures"):
        return f"{int(round(value)):,}"
    if key == "success_rate":
        return f"{value:.2f}%"
    if key == "cost_usd":
        return f"${value:,.4f}"
    return f"{value:,.1f}"


def _delta(key: str, cur: float, prev: float) -> str:
    if prev == 0:
        return "n/a" if cur == 0 else f"+{_fmt(key, cur)}"
    if key in ("tasks", "failures", "tokens_in", "tokens_out", "cost_usd"):
        pct