"""metrics/rollup.py — daily rollup + dashboard widget.

Replaces the single aggregate "100.0%" success figure with:
  * per-task-type success counts
  * a Wilson 95% lower bound on the aggregate success rate
  * a p95 / p50 latency split

Writes one JSON bucket per day to metrics/daily/{date}.json so trends are
queryable instead of recomputed from raw events.

Red flags:
  * any task category with >= 20 tasks and success rate < 95%
  * p95 latency more than 40% above the trailing 7-day mean p95
"""

from __future__ import annotations

import json
import math
import os
from collections import defaultdict
from datetime import date, timedelta
from typing import Iterable, Mapping, Sequence

DAILY_DIR = os.path.join("metrics", "daily")
Z_95 = 1.959963984540054  # two-sided 95% normal quantile
MIN_CATEGORY_TASKS = 20
MIN_CATEGORY_SUCCESS = 0.95
P95_RISE_THRESHOLD = 0.40
TRAILING_DAYS = 7


# ---------------------------------------------------------------------------
# statistics
# ---------------------------------------------------------------------------

def wilson_lower_bound(successes: int, total: int, z: float = Z_95) -> float:
    """Wilson score interval lower bound for a binomial proportion."""
    if total <= 0:
        return 0.0
    p = successes / total
    denom = 1.0 + z * z / total
    centre = p + z * z / (2.0 * total)
    margin = z * math.sqrt(p * (1.0 - p) / total + z * z / (4.0 * total * total))
    return max(0.0, (centre - margin) / denom)


def percentile(values: Sequence[float], q: float) -> float:
    """Nearest-rank-free linear-interpolated percentile. Empty input -> 0.0."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * q
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return float(ordered[int(pos)])
    frac = pos - low
    return float(ordered[low] * (1.0 - frac) + ordered[high] * frac)


# ---------------------------------------------------------------------------
# bucket construction
# ---------------------------------------------------------------------------

def build_bucket(day: date, events: Iterable[Mapping]) -> dict:
    """Aggregate raw task events into one daily bucket."""
    per_type: dict[str, dict[str, float]] = defaultdict(
        lambda: {"tasks": 0, "successes": 0, "latencies": []}
    )
    latencies: list[float] = []

    for event in events:
        category = str(event.get("task_type") or "unknown")
        bucket = per_type[category]
        bucket["tasks"] += 1
        if event.get("success"):
            bucket["successes"] += 1
        latency = event.get("latency_ms")
        if latency is not None:
            lat = float(latency)
            bucket["latencies"].append(lat)
            latencies.append(lat)

    total_tasks = sum(b["tasks"] for b in per_type.values())
    total_successes = sum(int(b["successes"]) for b in per_type.values())

    categories = {}
    for category, data in sorted(per_type.items()):
        tasks = int(data["tasks"])
        successes = int(data["successes"])
        categories[category] = {
            "tasks": tasks,
            "successes": successes,
            "failures": tasks - successes,
            "success_rate": (successes / tasks) if tasks else None,
            "p50_latency_ms": round(percentile(data["latencies"], 0.50), 2),
            "p95_latency_ms": round(percentile(data["latencies"], 0.95), 2),
        }

    return {
        "date": day.isoformat(),
        "tasks": total_tasks,
        "successes": total_successes,
        "aggregate_success_rate": (total_successes / total_tasks) if total_tasks else None,
        "aggregate_success_wilson_lb": round(
            wilson_lower_bound(total_successes, total_tasks), 6
        ),
        "latency_p50_ms": round(percentile(latencies, 0.50), 2),
        "latency_p95_ms": round(percentile(latencies, 0.95), 2),
        "categories": categories,
    }


def write_bucket(bucket: Mapping, directory: str = DAILY_DIR) -> str:
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, f"{bucket['date']}.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(bucket, handle, indent=2, sort_keys=True)
        handle.write("\n")
    return path


def read_bucket(day: date, directory: str = DAILY_DIR) -> dict | None:
    path = os.path.join(directory, f"{day.isoformat()}.json")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


# ---------------------------------------------------------------------------
# red flags
# ---------------------------------------------------------------------------

def category_flags(bucket: Mapping) -> list[str]:
    flags = []
    for category, data in sorted(bucket["categories"].items()):
        if data["tasks"] >= MIN_CATEGORY_TASKS:
            rate = data["success_rate"] or 0.0
            if rate < MIN_CATEGORY_SUCCESS:
                flags.append(
                    f"{category}: {rate * 100:.1f}% success over "
                    f"{data['tasks']} tasks (< {MIN_CATEGORY_SUCCESS * 100:.0f}%)"
                )
    return flags


def latency_flags(history: Sequence[Mapping]) -> list[str]:
    """Compare today's p95 against the trailing 7-day mean p95."""
    if not history:
        return []
    today = history[-1]
    trailing = history[-(TRAILING_DAYS + 1):-1]
    if not trailing:
        return []
    baseline = sum(b["latency_p95_ms"] for b in trailing) / len(trailing)
    if baseline <= 0:
        return []
    current = today["latency_p95_ms"]
    rise = (current - baseline) / baseline
    if rise > P95_RISE_THRESHOLD:
        return [
            f"p95 latency {current:.0f}ms is {rise * 100:.0f}% above the "
            f"{len(trailing)}-day mean of {baseline:.0f}ms "
            f"(threshold {P95_RISE_THRESHOLD * 100:.0f}%)"
        ]
    return []


def evaluate(bucket: Mapping, history: Sequence[Mapping]) -> list[str]:
    return category_flags(bucket) + latency_flags(history)


# ---------------------------------------------------------------------------
# widget
# ---------------------------------------------------------------------------

def render_widget(bucket: Mapping, flags: Sequence[str]) -> str:
    rate = bucket["aggregate_success_rate"]
    rate_text = "n/a" if rate is None else f"{rate * 100:.1f}%"
    lines = [
        "Success by Task Category + Latency p95",
        "=" * 42,
        f"Aggregate success : {rate_text} "
        f"({bucket['successes']}/{bucket['tasks']})",
        f"Wilson 