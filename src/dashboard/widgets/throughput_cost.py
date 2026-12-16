```python
#!/usr/bin/env python3
"""Dashboard widget: Throughput & Unit Economics.

Renders four panels from `metrics/tasks.jsonl`:

  1. tasks/hour sparkline over the trailing 7 days
  2. p50 / p95 duration per task_type
  3. median tokens and estimated cost per task_type
  4. stacked bar of verified vs unverified successes

Pass `--json` to emit the same data as machine-readable JSON for an
external monitor instead of rendering the text panels.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

METRICS_PATH = Path("metrics/tasks.jsonl")
WINDOW_DAYS = 7
SPARK_RAMP = " .:-=+*#%@"
BAR_WIDTH = 40

# Per-model pricing in USD per 1K tokens (input, output).
PRICING: Dict[str, Tuple[float, float]] = {
    "default": (0.003, 0.015),
    "gpt-4o": (0.0025, 0.01),
    "gpt-4o-mini": (0.00015, 0.0006),
    "claude-sonnet": (0.003, 0.015),
    "claude-haiku": (0.00025, 0.00125),
}


@dataclass
class Task:
    ts: datetime
    task_type: str
    duration_s: float
    tokens: int
    model: str
    verified: bool
    ok: bool


@dataclass
class WidgetData:
    generated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    window_days: int = WINDOW_DAYS
    tasks_per_hour: List[Dict[str, Any]] = field(default_factory=list)
    durations_by_type: Dict[str, Dict[str, float]] = field(default_factory=dict)
    cost_by_type: Dict[str, Dict[str, float]] = field(default_factory=dict)
    success_stack: Dict[str, Dict[str, int]] = field(default_factory=dict)
    totals: Dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# loading
# --------------------------------------------------------------------------- #
def _parse_ts(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def load_tasks(path: Path) -> List[Task]:
    tasks: List[Task] = []
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                tasks.append(
                    Task(
                        ts=_parse_ts(rec["ts"]),
                        task_type=rec.get("task_type", "unknown"),
                        duration_s=float(rec.get("duration_s", 0.0)),
                        tokens=int(rec.get("tokens", 0)),
                        model=rec.get("model", "default"),
                        verified=bool(rec.get("verified", False)),
                        ok=bool(rec.get("ok", False)),
                    )
                )
            except (KeyError, ValueError, json.JSONDecodeError) as exc:
                print(f"warn: {path}:{lineno}: {exc}", file=sys.stderr)
    return tasks


# --------------------------------------------------------------------------- #
# panel builders
# --------------------------------------------------------------------------- #
def panel_sparkline(tasks: List[Task], now: datetime) -> List[Dict[str, Any]]:
    """Tasks per hour, bucketed, for the trailing 7 days."""
    start = now - timedelta(days=WINDOW_DAYS)
    buckets: Dict[int, int] = defaultdict(int)
    for t in tasks:
        if t.ts < start or t.ts > now:
            continue
        hour = int((t.ts - start).total_seconds() // 3600)
        buckets[hour] += 1

    series = []
    for i in range(WINDOW_DAYS * 24):
        bucket_start = start + timedelta(hours=i)
        series.append(
            {
                "hour": bucket_start.isoformat(),
                "count": buckets.get(i, 0),
            }
        )
    return series


def panel_durations(tasks: List[Task]) -> Dict[str, Dict[str, float]]:
    by_type: Dict[str, List[float]] = defaultdict(list)
    for t in tasks:
        by_type[t.task_type].append(t.duration_s)

    out: Dict[str, Dict[str, float]] = {}
    for task_type, durations in by_type.items():
        ordered = sorted(durations)
        out[task_type] = {
            "n": len(ordered),
            "p50": _percentile(ordered, 0.50),
            "p95": _percentile(ordered, 0.95),
            "max": ordered[-1],
        }
    return dict(sorted(out.items()))


def panel_cost(tasks: List[Task]) -> Dict[str, Dict[str, float]]:
    by_type: Dict[str, List[Tuple[int, str]]] = defaultdict(list)
    for t in tasks:
        by_type[t.task_type].append((t.tokens, t.model))

    out: Dict[str, Dict[str, float]] = {}
    for task_type, rows in by_type.items():
        tokens = [r[0] for r in rows]
        cost = sum(_estimate_cost(tok, model) for tok, model in rows)
        out[task_type] = {
            "n": len(rows),
            "median_tokens": statistics.median(tokens) if tokens else 0.0,
            "total_tokens": float(sum(tokens)),
            "total_cost_usd": round(cost, 6),
            "cost_per_task_usd": round(cost / len(rows), 6) if rows else 0.0,
        }
    return dict(sorted(out.items()))


def panel_success_stack(tasks: List[Task]) -> Dict[str, Dict[str, int]]:
    out: Dict[str, Dict[str, int]] = {}
    for t in tasks:
        bucket = out.setdefault(t.task_type, {"verified": 0, "unverified": 0})
        if t.ok:
            bucket["verified" if t.verified else "unverified"] += 1
    return dict(sorted(out.items()))


def _estimate_cost(tokens: int, model: str) -> float:
    rate_in, rate_out = PRICING.get(model, PRICING["default"])
    # Assume a 70/30 input/output split when the record carries no breakdown.
    return (tokens * 0.7 / 1000) * rate_in + (tokens * 0.3 / 1000) * rate_out


def _percentile(ordered: List[float], q: float) -> float:
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return ordered[0]
    pos = q * (len(ordered) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return ordered[lo] * (1 - frac) + ordered[hi] * frac


def build_data(tasks: List[Task], now: Optional[datetime] = None) -> WidgetData:
    now = now or datetime.now(timezone.utc)
    data = WidgetData()
    data.tasks_per_hour = panel_sparkline(tasks, now)
    data.durations_by_type = panel_durations(tasks)
    data.cost_by_type = panel_cost(tasks)
    data.success_stack = panel_success_stack(tasks)
    data.totals = {
        "tasks": len(tasks),
        "tasks_in_window": sum(b["count"] for b in data.tasks_per_hour),
        "total_cost_usd": round(sum(c["total_cost_usd"] for c in data.cost_by_type.values()), 6),
    }
    return data


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
def _sparkline(series: List[Dict[str, Any]]) -> str:
    counts = [b["count"] for b in series]
    peak