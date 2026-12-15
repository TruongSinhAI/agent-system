```python
"""Daily summary reporting.

Extends the single-day scalar summary with:
  * per-task-type breakdown
  * p50 / p95 latency
  * token and cost totals
  * tool-call frequency histogram
  * day-over-day delta table

Each day's snapshot is persisted to ``reports/history/YYYY-MM-DD.json`` so that
7- and 30-day trends can be charted from real history instead of being inferred
from a single day's numbers.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

HISTORY_DIR = os.path.join("reports", "history")
SCHEMA_VERSION = 2

# USD per 1K tokens, by model tier. Override via PRICING.
PRICING: Mapping[str, Mapping[str, float]] = {
    "default": {"in": 0.003, "out": 0.015},
    "large": {"in": 0.010, "out": 0.030},
}


# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #
@dataclass
class TaskTypeStats:
    task_type: str
    runs: int = 0
    ok: int = 0
    failed: int = 0
    latency_ms: List[float] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    tool_calls: Dict[str, int] = field(default_factory=dict)

    @property
    def success_rate(self) -> float:
        return self.ok / self.runs if self.runs else 0.0

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out


@dataclass
class DailySnapshot:
    day: str
    runs: int = 0
    ok: int = 0
    failed: int = 0
    task_types: Dict[str, TaskTypeStats] = field(default_factory=dict)
    latency_ms: List[float] = field(default_factory=list)
    latency_p50_ms: float = 0.0
    latency_p95_ms: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    tokens_total: int = 0
    cost_usd: float = 0.0
    tool_calls: Dict[str, int] = field(default_factory=dict)
    tool_call_histogram: Dict[str, int] = field(default_factory=dict)
    generated_at: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def percentile(values: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile; 0.0 for an empty sample."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, int(round(pct / 100.0 * len(ordered))) - 1))
    return float(ordered[rank])


def _cost(tokens_in: int, tokens_out: int, tier: str = "default") -> float:
    rates = PRICING.get(tier, PRICING["default"])
    return round(tokens_in / 1000.0 * rates["in"] + tokens_out / 1000.0 * rates["out"], 6)


def _bucket(count: int) -> str:
    """Log-scale histogram bucket for a per-run tool-call count."""
    if count <= 0:
        return "0"
    lo = 1
    while lo * 2 <= count:
        lo *= 2
    return f"{lo}-{lo * 2 - 1}"


# --------------------------------------------------------------------------- #
# Build
# --------------------------------------------------------------------------- #
def build_daily_summary(events: Iterable[Mapping[str, Any]], day: str) -> DailySnapshot:
    snap = DailySnapshot(day=day)

    for ev in events:
        if ev.get("day") and ev["day"] != day:
            continue

        snap.runs += 1
        task_type = str(ev.get("task_type", "unknown"))
        ts = snap.task_types.setdefault(task_type, TaskTypeStats(task_type=task_type))

        if ev.get("ok"):
            snap.ok += 1
            ts.ok += 1
        else:
            snap.failed += 1
            ts.failed += 1

        latency = float(ev.get("latency_ms", 0.0))
        snap.latency_ms.append(latency)
        ts.latency_ms.append(latency)

        tin, tout = int(ev.get("tokens_in", 0)), int(ev.get("tokens_out", 0))
        snap.tokens_in += tin
        snap.tokens_out += tout
        ts.tokens_in += tin
        ts.tokens_out += tout

        tier = str(ev.get("model_tier", "default"))
        snap.cost_usd += _cost(tin, tout, tier)
        ts.cost_usd += _cost(tin, tout, tier)

        for name, count in (ev.get("tool_calls") or {}).items():
            snap.tool_calls[str(name)] = snap.tool_calls.get(str(name), 0) + int(count)
            ts.tool_calls[str(name)] = ts.tool_calls.get(str(name), 0) + int(count)

    snap.tokens_total = snap.tokens_in + snap.tokens_out
    snap.latency_p50_ms = round(percentile(snap.latency_ms, 50), 3)
    snap.latency_p95_ms = round(percentile(snap.latency_ms, 95), 3)
    snap.cost_usd = round(snap.cost_usd, 6)

    per_run: Dict[str, int] = {}
    for ev in events:
        if ev.get("day") and ev["day"] != day:
            continue
        total = sum(int(c) for c in (ev.get("tool_calls") or {}).values())
        bucket = _bucket(total)
        per_run[bucket] = per_run.get(bucket, 0) + 1
    snap.tool_call_histogram = dict(sorted(per_run.items()))

    for ts in snap.task_types.values():
        ts.cost_usd = round(ts.cost_usd, 6)

    return snap


# --------------------------------------------------------------------------- #
# Persistence
# --------------------------------------------------------------------------- #
def persist(snap: DailySnapshot, base_dir: str = HISTORY_DIR) -> str:
    os.makedirs(base_dir, exist_ok=True)
    path = os.path.join(base_dir, f"{snap.day}.json")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(snap.to_json())
    return path


def load_snapshot(day: str, base_dir: str = HISTORY_DIR) -> Optional[DailySnapshot]:
    path = os.path.join(base_dir, f"{day}.json")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return DailySnapshot(**json.load(fh))


def load_history(days: int, end: Optional[str] = None, base_dir: str = HISTORY_DIR) -> List[DailySnapshot]:
    """Load up to ``days`` most recent snapshots, oldest first."""
    end_day = date.fromisoformat(end) if end else date.today()
    out: List[DailySnapshot] = []
    for offset in range(days - 1, -1, -1):
        snap = load_snapshot