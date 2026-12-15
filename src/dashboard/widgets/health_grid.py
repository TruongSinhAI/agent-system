#!/usr/bin/env python3
"""health-grid — operational dashboard widget.

Renders a 7x24 heatmap of task volume by hour x day, coloured by mean latency
and overlaid with retry-count contours, plus three side panels:

  (a) top 5 task_types by cost_usd and by retry_count
  (b) "blind spots" — task_types with fewer than 10 samples in the window
  (c) KB growth sparkline — entries added / adopted per day

Usage:
    health-grid.py                      # render to screen
    health-grid.py --export png out.png # write PNG for dashboards
    health-grid.py --json               # machine-readable payload for alerting

Exit codes: 0 ok, 1 fatal error, 2 alerts raised (with --json --strict).
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import statistics
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

DAYS = 7
HOURS = 24
BLIND_SPOT_THRESHOLD = 10
TOP_N = 5

LATENCY_CMAP = "magma"
CONTOUR_CMAP = "cyan"


# --------------------------------------------------------------------------- #
# data model
# --------------------------------------------------------------------------- #
@dataclass
class Cell:
    day: int
    hour: int
    n: int = 0
    latency_sum_ms: float = 0.0
    retries: int = 0

    @property
    def mean_latency_ms(self) -> Optional[float]:
        return (self.latency_sum_ms / self.n) if self.n else None


@dataclass
class TaskTypeStat:
    task_type: str
    samples: int = 0
    cost_usd: float = 0.0
    retries: int = 0
    latency_sum_ms: float = 0.0

    @property
    def mean_latency_ms(self) -> Optional[float]:
        return (self.latency_sum_ms / self.samples) if self.samples else None


@dataclass
class KBDay:
    date: str
    added: int = 0
    adopted: int = 0


@dataclass
class Bundle:
    days: List[str]
    grid: List[List[Cell]]
    task_types: List[TaskTypeStat]
    kb: List[KBDay]
    source: str = "synthetic"


# --------------------------------------------------------------------------- #
# loading
# --------------------------------------------------------------------------- #
def empty_grid(days: Sequence[str]) -> List[List[Cell]]:
    return [[Cell(day=d, hour=h) for h in range(HOURS)] for d in range(len(days))]


def load_bundle(path: Optional[str]) -> Bundle:
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        days = raw.get("days") or [
            (datetime.now(timezone.utc).date() - timedelta(days=DAYS - 1 - i)).isoformat()
            for i in range(DAYS)
        ]
        grid = empty_grid(days)
        for row in raw.get("grid", []):
            d, h = int(row["day"]), int(row["hour"])
            if 0 <= d < len(grid) and 0 <= h < HOURS:
                c = grid[d][h]
                c.n = int(row.get("n", 0))
                c.latency_sum_ms = float(row.get("latency_sum_ms", 0.0))
                c.retries = int(row.get("retries", 0))
        tts = [
            TaskTypeStat(
                task_type=t["task_type"],
                samples=int(t.get("samples", 0)),
                cost_usd=float(t.get("cost_usd", 0.0)),
                retries=int(t.get("retries", 0)),
                latency_sum_ms=float(t.get("latency_sum_ms", 0.0)),
            )
            for t in raw.get("task_types", [])
        ]
        kb = [KBDay(date=k["date"], added=int(k.get("added", 0)), adopted=int(k.get("adopted", 0)))
              for k in raw.get("kb", [])]
        return Bundle(days=days, grid=grid, task_types=tts, kb=kb, source=path)

    if path:
        raise SystemExit(f"health-grid: source not found: {path}")
    return synthetic_bundle()


def synthetic_bundle() -> Bundle:
    """Deterministic stand-in data so the widget renders without a backend."""
    today = datetime.now(timezone.utc).date()
    days = [(today - timedelta(days=DAYS - 1 - i)).isoformat() for i in range(DAYS)]
    grid = empty_grid(days)
    for d in range(DAYS):
        for h in range(HOURS):
            base = 4 if 8 <= h < 20 else 1
            n = max(0, int(base * (1.6 if d < 5 else 1.0)))
            lat = 120 + 90 * math.sin((h - 4) / 24 * 2 * math.pi) + 40 * d
            grid[d][h].n = n
            grid[d][h].latency_sum_ms = lat * n
            grid[d][h].retries = int(n * 0.05) + (3 if h == 3 and d == 2 else 0)
    names = ["extract", "embed", "summarize", "classify", "dedupe", "index", "review", "archive"]
    tts = [
        TaskTypeStat(
            task_type=n,
            samples=[812, 430, 96, 58, 12, 7, 3, 0][i],
            cost_usd=[18.4, 9.1, 3.2, 1.1, 0.4, 0.2, 0.05, 0.0][i],
            retries=[41, 22, 18, 3, 1, 0, 0, 0][i],
            latency_sum_ms=[812 * 210, 430 * 95, 96 * 640, 58 * 55, 12 * 30, 7 * 25, 3 * 20, 0.0][i],
        )
        for i, n in enumerate(names)
    ]
    kb = [KBDay