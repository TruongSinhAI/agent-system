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
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Sparkline glyphs
# --------------------------------------------------------------------------

ANSI_BLOCKS = "▁▂▃▄▅▆▇█"
PLAIN_BLOCKS = "._-:~=+*#"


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
    cutoff = date.today() - timedelta(days=days - 1)
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            d = date.fromisoformat(r["day"])
            if d < cutoff:
                continue
            t = out.setdefault(r["task_type"], TaskType(r["task_type"]))
            sl = t.days.setdefault(d, DaySlice(d))
            sl.n += 1
            sl.latencies.append(float(r["latency_ms"]))
            sl.tokens += int(r.get("tokens", 0))
            sl.cost += float(r.get("cost", 0.0))
            sl.retries += int(r.get("retries", 0))
            sl.repairs += int(r.get("repairs", 0))
            sl.kb_hits += int(r.get("kb_hits", 0))
            sl.kb_lookups += int(r.get("kb_lookups", 0))
    return out


def _demo(days: int) -> Dict[str, TaskType]:
    """Synthetic fleet data; `retrieval` is the injected p95 regression."""
    import random
    rng = random.Random(1729)
    spec = {
        "summarize":   (900, 1.00),
        "extract":     (1400, 1.00),
        "code_patch":  (5200, 1.00),
        "retrieval":   (1100, 2.35),   # p95 blows out on the last 3 days
        "classify":    (320, 1.00),
    }
    today = date.today()
    out: Dict[str, TaskType] = {}
    for name, (base, blow) in spec.items():
        t = TaskType(name)
        for i in range(days):
            d = today - timedelta(days=days - 1 - i)
            hot = blow if i >= days - 3 else 1.0
            n = rng.randint(40,