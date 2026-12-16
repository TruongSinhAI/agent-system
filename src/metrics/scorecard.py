```python
#!/usr/bin/env python3
"""
scorecard.py — non-saturating quality dashboard for the agent fleet.

Replaces the old single-number "success rate" panel, which saturated at ~100%
and stopped discriminating between healthy and degraded days. The scorecard
tracks four dimensions that do not saturate:

  1. latency      p50 / p95 per task_type
  2. spend        tokens + cost per task
  3. churn        retry / repair count per task
  4. retrieval    KB hit rate

Output is a 7-day sparkline table plus a "regression candidates" list that
ranks task_types by the largest p95 latency increase week-over-week.

Usage:
    python scorecard.py                 # render to stdout (ANSI sparklines)
    python scorecard.py --cli           # force plain-text CLI rendering
    python scorecard.py --json          # machine-readable dump
    python scorecard.py --days 14       # widen the window
    python scorecard.py --source sqlite://fleet.db
    python scorecard.py health          # write reports/scorecard-YYYY-MM-DD.md
    python scorecard.py health --watch  # re-render every 5 minutes
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Sparkline glyphs
# --------------------------------------------------------------------------

ANSI_BLOCKS = "▁▂▃▄▅▆▇█"
PLAIN_BLOCKS = "._-:~=+*#"

REPORT_DIR = "reports"
WATCH_INTERVAL_SECONDS = 5 * 60
STALE_KB_DAYS = 14

METRICS_SCHEMA = """
CREATE TABLE IF NOT EXISTS metrics_runs (
    run_ts      TEXT    NOT NULL,
    task_type   TEXT    NOT NULL,
    latency_ms  REAL    NOT NULL,
    tokens      INTEGER NOT NULL DEFAULT 0,
    success     INTEGER NOT NULL DEFAULT 0,
    kb_hits     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_metrics_runs_ts
    ON metrics_runs (run_ts);
CREATE INDEX IF NOT EXISTS ix_metrics_runs_type
    ON metrics_runs (task_type, run_ts);

CREATE TABLE IF NOT EXISTS knowledge_entries (
    kb_id          TEXT PRIMARY KEY,
    title          TEXT NOT NULL DEFAULT '',
    last_retrieved TEXT
);
"""


def ensure_schema(con: sqlite3.Connection) -> None:
    """Create the metrics_runs / knowledge_entries tables if absent."""
    con.executescript(METRICS_SCHEMA)
    con.commit()


def sparkline(values: Sequence[float], *, plain: bool = False,
              lo: Optional[float] = None, hi: Optional[float] = None) -> str:
    """Render a sequence of floats as a one-cell-per-day sparkline."""
    glyphs = PLAIN_BLOCKS if plain else ANSI_BLOCKS
    if not values:
        return ""
    vmin = lo if lo is not None else min(values)
    vmax = hi if hi is not None else max(values)
    if vmax <= vmin:
        return glyphs[len(glyphs) // 2] * len(values)
    span = vmax - vmin
    out = []
    for v in values:
        idx = int((v - vmin) / span * (len(glyphs) - 1) + 0.5)
        out.append(glyphs[max(0, min(len(glyphs) - 1, idx))])
    return "".join(out)


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------

@dataclass
class DaySlice:
    """One day of aggregate telemetry for one task_type."""
    day: date
    n: int = 0
    latencies: List[float] = field(default_factory=list)
    tokens: int = 0
    cost: float = 0.0
    retries: int = 0
    repairs: int = 0
    kb_hits: int = 0
    kb_lookups: int = 0
    successes: int = 0

    # --- derived, non-saturating dimensions -------------------------------
    @property
    def p50(self) -> float:
        return statistics.median(self.latencies) if self.latencies else 0.0

    @property
    def p95(self) -> float:
        if not self.latencies:
            return 0.0
        s = sorted(self.latencies)
        k = max(0, min(len(s) - 1, int(math.ceil(0.95 * len(s))) - 1))
        return s[k]

    @property
    def tokens_per_task(self) -> float:
        return self.tokens / self.n if self.n else 0.0

    @property
    def cost_per_task(self) -> float:
        return self.cost / self.n if self.n else 0.0

    @property
    def churn_per_task(self) -> float:
        return (self.retries + self.repairs) / self.n if self.n else 0.0

    @property
    def kb_hit_rate(self) -> float:
        return self.kb_hits / self.kb_lookups if self.kb_lookups else 0.0

    @property
    def success_rate(self) -> float:
        return self.successes / self.n if self.n else 0.0


@dataclass
class TaskType:
    name: str
    days: Dict[date, DaySlice] = field(default_factory=dict)

    def series(self, days: Sequence[date], attr: str) -> List[float]:
        return [getattr(self.days.get(d, DaySlice(d)), attr) for d in days]


# --------------------------------------------------------------------------
# Source adapters
# --------------------------------------------------------------------------

def load_telemetry(source: str, days: int) -> Dict[str, TaskType]:
    """Load per-task_type daily slices.

    `source` may be a sqlite:// URI, a .jsonl path, or "demo" for the
    built-in synthetic generator used by tests and the --cli smoke path.
    """
    if source.startswith("sqlite://"):
        return _load_sqlite(source[len("sqlite://"):], days)
    if source.endswith(".jsonl"):
        return _load_jsonl(source, days)
    return _demo(days)


def _load_sqlite(path: str, days: int) -> Dict[str, TaskType]:
    import sqlite3
    con = sqlite3.connect(path)
    ensure_schema(con)
    out: Dict[str, TaskType] = {}
    rows = con.execute(
        """
        SELECT task_type, day, count(*),
               sum(tokens), sum(cost), sum(retries), sum(repairs),
               sum(kb_hits), sum(kb_lookups)
        FROM runs WHERE day >= date('now', ?) GROUP BY task_type, day
        """,
        (f"-{days} day",),
    )
    for tt, day, n, tok, cost, ret, rep, hit, look in rows:
        t = out.setdefault(tt, TaskType(tt))
        t.days[date.fromisoformat(day)] = DaySlice(
            date.fromisoformat(day), n, [], tok or 0, cost or 0.0,
            ret or 0, rep or 0, hit or 0, look or 0,
        )
    for tt, t in out.items():
        for d, sl in t.days.items():
            sl.latencies = [r[0] for r in con.execute(
                "SELECT latency_ms FROM runs WHERE task_type=? AND day=?",
                (tt, d.isoformat()))]
    return out


def _load_jsonl(path: str, days: int) -> Dict[str, TaskType]:
    out: Dict[str, TaskType] = {}
    cutoff = date.today()