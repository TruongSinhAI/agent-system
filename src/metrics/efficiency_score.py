```python
#!/usr/bin/env python3
"""Efficiency scorer and daily report CLI.

Computes, per task and per day:
  * latency p50 / p95
  * token cost
  * tool-call count
  * retry count

Then emits a composite score:

    score = 1 / (normalized_cost * normalized_latency)

and writes it to ``metrics/daily/<date>.json``.

Exposes a ``report daily`` CLI command that prints a table of
day-over-day deltas and flags (in red) any metric that degrades by
more than 20%.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, List, Mapping, Optional, Sequence

METRICS_DIR = os.environ.get("EFFICIENCY_METRICS_DIR", "metrics/daily")
DEGRADATION_THRESHOLD = 0.20  # 20%

# --------------------------------------------------------------------------
# statistics helpers
# --------------------------------------------------------------------------


def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile over a non-empty sequence."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * (pct / 100.0)
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return float(ordered[int(pos)])
    frac = pos - low
    return float(ordered[low] * (1 - frac) + ordered[high] * frac)


def p50(values: Sequence[float]) -> float:
    return percentile(values, 50)


def p95(values: Sequence[float]) -> float:
    return percentile(values, 95)


# --------------------------------------------------------------------------
# aggregation
# --------------------------------------------------------------------------


def _day_of(record: Mapping) -> str:
    ts = record.get("timestamp") or record.get("ts")
    if isinstance(ts, str):
        return ts[:10]
    if isinstance(ts, (int, float)):
        return datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d")
    if isinstance(ts, datetime):
        return ts.strftime("%Y-%m-%d")
    return record.get("date") or date.today().isoformat()


def aggregate(records: Iterable[Mapping]) -> Dict[str, Dict]:
    """Group task records by day and compute the per-day efficiency metrics."""
    by_day: Dict[str, List[Mapping]] = defaultdict(list)
    for rec in records:
        by_day[_day_of(rec)].append(rec)

    days: Dict[str, Dict] = {}
    for day in sorted(by_day):
        recs = by_day[day]
        latencies = [float(r.get("latency_ms", 0.0)) for r in recs]
        tokens = sum(int(r.get("tokens", 0)) for r in recs)
        tool_calls = sum(int(r.get("tool_calls", 0)) for r in recs)
        retries = sum(int(r.get("retries", 0)) for r in recs)
        days[day] = {
            "date": day,
            "tasks": len(recs),
            "latency_p50_ms": round(p50(latencies), 3),
            "latency_p95_ms": round(p95(latencies), 3),
            "token_cost": tokens,
            "tool_calls": tool_calls,
            "retries": retries,
        }
    return days


def normalize(days: Dict[str, Dict], keys: Sequence[str]) -> Dict[str, Dict[str, float]]:
    """Min-max normalize the given metric keys across all days."""
    out: Dict[str, Dict[str, float]] = {}
    for key in keys:
        vals = [d[key] for d in days.values()]
        lo, hi = min(vals), max(vals)
        span = hi - lo
        for day, metrics in days.items():
            out.setdefault(day, {})[key] = 1.0 if span == 0 else (metrics[key] - lo) / span
    return out


def score(days: Dict[str, Dict]) -> Dict[str, Dict]:
    """Attach normalized cost/latency and the composite score to each day."""
    norms = normalize(days, ["token_cost", "latency_p95_ms"])
    for day, metrics in days.items():
        n_cost = norms[day]["token_cost"]
        n_lat = norms[day]["latency_p95_ms"]
        denom = n_cost * n_lat
        metrics["normalized_cost"] = round(n_cost, 6)
        metrics["normalized_latency"] = round(n_lat, 6)
        metrics["score"] = 0.0 if denom == 0 else round(1.0 / denom, 6)
    return days


# --------------------------------------------------------------------------
# persistence
# --------------------------------------------------------------------------


def write_daily(days: Dict[str, Dict], out_dir: str = METRICS_DIR) -> List[str]:
    os.makedirs(out_dir, exist_ok=True)
    written = []
    for day, metrics in days.items():
        path = os.path.join(out_dir, f"{day}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(metrics, fh, indent=2, sort_keys=True)
            fh.write("\n")
        written.append(path)
    return written


def read_daily(day: str, out_dir: str = METRICS_DIR) -> Optional[Dict]:
    path = os.path.join(out_dir, f"{day}.json")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


# --------------------------------------------------------------------------
# report
# --------------------------------------------------------------------------

METRIC_ORDER = [
    ("latency_p50_ms", "latency p50"),
    ("latency_p95_ms", "latency p95"),
    ("token_cost", "token cost"),
    ("tool_calls", "tool calls"),
    ("retries", "retries"),
    ("score", "score"),
]


def delta(cur: float, prev: float) -> Optional[float]:
    if prev == 0:
        return None
    return (cur - prev) / abs(prev)


def _red(text: str) -> str:
    return f"\033[31m{text}\033[0m" if sys.stdout.isatty() else text


def render_report(rows: Sequence[tuple]) -> str:
    header = f"{'day':<12}{'metric':<14}{'prev':>14}{'curr':>14}{'delta':>10}  flag"
    lines = [header, "-" * len(header)]
    for day, label, prev, cur, d in rows:
        if d is None:
            dtxt, flag = "n/a", ""
        else:
            dtxt = f"{d * 100:+.1f}%"
            flag = "RED" if d > DEGRADATION_THRESHOLD else ""
            if flag:
                dtxt = _red(dtxt)
                flag = _red(flag)
        lines.append(
            f"{day:<12}{label:<14}{prev:>14.2f}{cur:>14.2f}{dtxt:>10}  {flag}"
        )
    return "\n".join(lines)


def report_daily(
    days: Sequence[str], out_dir: str = METRICS_DIR
) -> str:
    """Print day-over-day deltas for the given days, flagging >20% degradation."""
    rows = []
    for i in range(1, len(days)):
        prev_day, cur_day = days[i - 1], days[i]
        prev = read_daily(prev_day, out_dir)
        cur = read_daily(cur_day, out_dir)
        if not prev or not cur:
            continue
        for key, label in METRIC_ORDER:
            rows.append((cur_day, label, float(prev.get(key, 0)), float(cur