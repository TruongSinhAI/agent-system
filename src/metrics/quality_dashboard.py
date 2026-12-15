```python
"""Terminal dashboard CLI command.

Renders four panels beyond the current totals:
  1. latency p50/p95 per task type
  2. token cost per task type with week-over-week delta
  3. KB retrieval hit-rate trend
  4. 'no-signal' warning when failures == 0 for 7+ days

`--json` emits the same data as machine-readable output for piping into
existing monitoring.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import date, timedelta
from typing import Any, Dict, List, Sequence

NO_SIGNAL_DAYS = 7
TREND_DAYS = 14


# --------------------------------------------------------------------------
# data access
# --------------------------------------------------------------------------

def _load_runs(store: Any, since: date) -> List[Dict[str, Any]]:
    return [r for r in store.query(since=since) if not r.get("replay")]


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((pct / 100.0) * (len(ordered) - 1))))
    return ordered[idx]


# --------------------------------------------------------------------------
# panel 1: latency p50/p95 per task type
# --------------------------------------------------------------------------

def latency_panel(runs: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    by_type: Dict[str, List[float]] = {}
    for run in runs:
        by_type.setdefault(run["task_type"], []).append(float(run["latency_ms"]))

    rows = []
    for task_type in sorted(by_type):
        samples = by_type[task_type]
        rows.append(
            {
                "task_type": task_type,
                "n": len(samples),
                "p50_ms": round(_percentile(samples, 50), 1),
                "p95_ms": round(_percentile(samples, 95), 1),
            }
        )
    return {"title": "Latency p50/p95 by task type", "rows": rows}


# --------------------------------------------------------------------------
# panel 2: token cost per task type with week-over-week delta
# --------------------------------------------------------------------------

def token_cost_panel(runs: Sequence[Dict[str, Any]], today: date) -> Dict[str, Any]:
    this_week = today - timedelta(days=7)
    last_week = today - timedelta(days=14)

    def totals(start: date, end: date) -> Dict[str, float]:
        out: Dict[str, float] = {}
        for run in runs:
            day = run["day"]
            if start <= day < end:
                out[run["task_type"]] = out.get(run["task_type"], 0.0) + float(
                    run["token_cost"]
                )
        return out

    current = totals(this_week, today)
    previous = totals(last_week, this_week)

    rows = []
    for task_type in sorted(set(current) | set(previous)):
        now = current.get(task_type, 0.0)
        was = previous.get(task_type, 0.0)
        delta_pct = None if was == 0.0 else round((now - was) / was * 100.0, 1)
        rows.append(
            {
                "task_type": task_type,
                "cost_this_week": round(now, 4),
                "cost_last_week": round(was, 4),
                "delta_pct": delta_pct,
            }
        )
    return {"title": "Token cost by task type (WoW)", "rows": rows}


# --------------------------------------------------------------------------
# panel 3: KB retrieval hit-rate trend
# --------------------------------------------------------------------------

def hit_rate_panel(runs: Sequence[Dict[str, Any]], today: date) -> Dict[str, Any]:
    buckets: Dict[date, List[bool]] = {}
    for run in runs:
        if not run.get("kb_retrieved"):
            continue
        buckets.setdefault(run["day"], []).append(bool(run["kb_hit"]))

    days = [today - timedelta(days=i) for i in range(TREND_DAYS - 1, -1, -1)]
    series = []
    for day in days:
        hits = buckets.get(day, [])
        series.append(
            {
                "day": day.isoformat(),
                "retrievals": len(hits),
                "hit_rate": round(sum(hits) / len(hits) * 100.0, 1) if hits else None,
            }
        )
    return {"title": "KB retrieval hit-rate trend", "series": series}


# --------------------------------------------------------------------------
# panel 4: no-signal warning
# --------------------------------------------------------------------------

def no_signal_panel(runs: Sequence[Dict[str, Any]], today: date) -> Dict[str, Any]:
    cutoff = today - timedelta(days=NO_SIGNAL_DAYS)
    recent_failures = [r for r in runs if r["day"] >= cutoff and not r["ok"]]
    quiet = len(recent_failures) == 0

    last_failure = max((r["day"] for r in runs if not r["ok"]), default=None)
    return {
        "title": "No-signal warning",
        "quiet": quiet,
        "window_days": NO_SIGNAL_DAYS,
        "failures_in_window": len(recent_failures),
        "last_failure": last_failure.isoformat() if last_failure else None,
        "message": (
            f"No failures recorded for {NO_SIGNAL_DAYS}+ days — pipeline may be idle "
            "or silently dropping work."
            if quiet
            else ""
        ),
    }


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------

def _text(panel: Dict[str, Any]) -> str:
    lines = [panel["title"], "-" * len(panel["title"])]
    if "rows" in panel:
        for row in panel["rows"]:
            if "p95_ms" in row:
                lines.append(
                    f"  {row['task_type']:<20} n={row['n']:<5} "
                    f"p50={row['p50_ms']:>8.1f}ms p95={row['p95_ms']:>8.1f}ms"
                )
            else:
                delta = (
                    "n/a" if row["delta_pct"] is None else f"{row['delta_pct']:+.1f}%"
                )
                lines.append(
                    f"  {row['task_type']:<20} {row['cost_this_week']:>10.4f} "
                    f"(prev {row['cost_last_week']:>10.4f}) {delta:>8}"
                )
    if "series" in panel:
        for point in panel["series"]:
            rate = "  --" if point["hit_rate"] is None else f"{point['hit_rate']:>5.1f}%"
            lines.append(f"  {point['day']}  {rate}  n={point['retrievals']}")
    if "message" in panel and panel["message"]:
        lines.append(f"  ! {panel['message']}")
    return "\n".join(lines)


def render_dashboard(store: Any, today: date) -> Dict[str, Any]:
    runs = _load_runs(store, today - timedelta(days=TREND_DAYS))
    return {
        "generated_at": today.isoformat(),
        "panels": [
            latency_panel(runs),
            token_cost_panel(runs, today),
            hit_rate_panel(runs, today),
            no_signal_panel(runs, today),
        ],
    }


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dashboard")
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit JSON instead of the terminal widget