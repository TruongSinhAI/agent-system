"""metrics.py — task metrics reporting CLI + dashboard widget.

Adds:
  * `metrics report [--window 7d] [--json] [--out FILE]`
  * dashboard widget rendering the dimensions previously missing from the
    report: p50/p95 latency per task type, token/cost per task, retry count,
    and success rate segmented by task type and by hour-of-day.

Output is JSON plus a 7-day sparkline table.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Sequence

SPARK = " .:-=+*#%@"

WINDOWS = {"24h": timedelta(hours=24), "3d": timedelta(days=3),
           "7d": timedelta(days=7), "30d": timedelta(days=30)}

DEFAULT_WINDOW = "7d"


# --------------------------------------------------------------------------
# data model
# --------------------------------------------------------------------------

@dataclass
class TaskEvent:
    task_type: str
    ts: datetime
    latency_ms: float
    tokens_in: int
    tokens_out: int
    cost_usd: float
    retries: int
    ok: bool


@dataclass
class Bucket:
    n: int = 0
    ok: int = 0
    retries: int = 0
    tokens: int = 0
    cost: float = 0.0
    latencies: list = field(default_factory=list)

    def add(self, e: TaskEvent) -> None:
        self.n += 1
        self.ok += 1 if e.ok else 0
        self.retries += e.retries
        self.tokens += e.tokens_in + e.tokens_out
        self.cost += e.cost_usd
        self.latencies.append(e.latency_ms)

    def p(self, q: float) -> float:
        if not self.latencies:
            return 0.0
        xs = sorted(self.latencies)
        k = min(len(xs) - 1, max(0, int(math.ceil(q * len(xs))) - 1))
        return round(xs[k], 2)

    def as_dict(self) -> dict:
        return {
            "count": self.n,
            "success_rate": round(self.ok / self.n, 4) if self.n else None,
            "latency_p50_ms": self.p(0.50),
            "latency_p95_ms": self.p(0.95),
            "tokens_per_task": round(self.tokens / self.n, 1) if self.n else 0.0,
            "cost_per_task_usd": round(self.cost / self.n, 6) if self.n else 0.0,
            "retries_per_task": round(self.retries / self.n, 3) if self.n else 0.0,
            "retries_total": self.retries,
            "cost_total_usd": round(self.cost, 6),
        }


def _group(events: Iterable[TaskEvent], key) -> dict:
    out: dict = defaultdict(Bucket)
    for e in events:
        out[key(e)].add(e)
    return dict(out)


# --------------------------------------------------------------------------
# report
# --------------------------------------------------------------------------

def build_report(events: Sequence[TaskEvent], window: str = DEFAULT_WINDOW,
                 now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    span = WINDOWS[window]
    start = now - span
    days = max(1, span.days or 1)

    win = [e for e in events if start <= e.ts <= now]

    by_type = {k: v.as_dict() for k, v in sorted(
        _group(win, lambda e: e.task_type).items())}
    by_hour = {f"{h:02d}": v.as_dict() for h, v in sorted(
        _group(win, lambda e: e.ts.hour).items())}

    spark: dict[str, list[str]] = {}
    per_day_type: dict[str, dict[str, Bucket]] = defaultdict(lambda: defaultdict(Bucket))
    per_day_hour: dict[str, dict[str, Bucket]] = defaultdict(lambda: defaultdict(Bucket))
    for e in win:
        d = e.ts.date().isoformat()
        per_day_type[d][e.task_type].add(e)
        per_day_hour[d][f"{e.ts.hour:02d}"].add(e)

    day_keys = [d.isoformat() for d in sorted(
        {e.ts.date() for e in win})] or [(start + timedelta(days=i)).date().isoformat()
                                         for i in range(days)]

    def sparkline(vals: Sequence[float]) -> str:
        if not vals or max(vals) == 0:
            return SPARK[0] * len(vals)
        top = max(vals)
        return "".join(SPARK[min(len(SPARK) - 1, int(v / top * (len(SPARK) - 1)))]
                       for v in vals)

    for t in sorted({e.task_type for e in win}):
        spark[f"latency_p95:{t}"] = sparkline(
            [per_day_type[d][t].p(0.95) for d in day_keys])
        spark[f"success:{t}"] = sparkline(
            [per_day_type[d][t].as_dict()["success_rate"] or 0.0 for d in day_keys])
        spark[f"retries:{t}"] = sparkline(
            [per_day_type[d][t].as_dict()["retries_per_task"] for d in day_keys])
        spark[f"tokens:{t}"] = sparkline(
            [per_day_type[d][t].as_dict()["tokens_per_task"] for d in day_keys])
    spark["latency_p95:all"] = sparkline(
        [_group([e for e in win if e.ts.date().isoformat() == d],
                lambda e: e.task_type)[k].p(0.95)
         for d in day_keys for k in per_day_type[d]])
    spark["success:all"] = sparkline(
        [(_group([e for e in win if e.ts.date().isoformat() == d],
                 lambda e: e.task_type)[k].ok /
          max(1, _group([e for e in win if e.ts.date().isoformat() == d],
                        lambda e: e.task_type)[k].n))
         for d in day_keys for k in per_day_type[d]])

    return {
        "window": window,
        "start": start.isoformat(),
        "end": now.isoformat(),
        "days": day_keys,
        "totals": {"count": len(win),
                   "success_rate": round(sum(e.ok for e in win) / len(win), 4) if win else None,
                   "cost_total_usd": round(sum(e.cost_usd for e in win), 6)},
        "by_task_type": by_type,
        "by_hour_of_day": by_hour,
        "sparklines": spark,
    }


# --------------------------------------------------------------------------
# sparkline table
# --------------------------------------------------------------------------

def sparkline_table(report: dict) -> str:
    days = report["days"]
    rows = [("metric", *[d[5:] for d in days])]
    for name, vals in sorted(report["sparklines"].items()):
        rows.append((name, *list(vals)))
    w = max(len(r[0]) for r in rows)
    cw = max(3, max((len(c) for r in rows for c in r[1:]), default=3))
    line = "  ".join([" " * w] + ["-" * cw for _ in days])
    body = ["  ".join([r[0].ljust(w)] + [c.rjust(cw) for c in r[1:]