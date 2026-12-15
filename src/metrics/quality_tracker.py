"""
quality_metrics.py — A quality metrics module that goes beyond binary success/failure.

Tracks per task: wall-clock latency (p50/p95), token/cost consumption, retry count,
human-override/edit distance, and resolution_depth (steps taken vs. minimum plausible steps).
Exposes `metrics report --window 7d` and `metrics baseline` subcommands.
Surfaces the three worst outliers per day (slowest, most expensive, most retries)
in the daily summary.

Success-quality instrumentation: '100% success / 0 failures' is a suspiciously flat
signal, so every task also records duration_ms, retry_count, token_cost,
tool_call_count, and a boolean `clean_success` (succeeded with 0 retries and under
the p90 duration for that task_type). `metrics quality --window 24h` returns
clean_success_rate, p50/p90/p99 duration, and cost-per-task per task_type.
Records are appended to metrics/quality.jsonl and `--dashboard` prints an ASCII
sparkline of the last 14 days.
"""

import argparse
import json
import math
import statistics
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

QUALITY_STORE = Path("metrics/quality.jsonl")
SPARKLINE_CHARS = " .:-=+*#%@"
DASHBOARD_DAYS = 14


# ---------------------------------------------------------------------------
# Per-task metric record
# ---------------------------------------------------------------------------

@dataclass
class TaskMetrics:
    """Quality metrics for a single task execution."""
    task_id: str
    timestamp: datetime
    success: bool

    # Wall-clock latency
    latency_ms: float = 0.0

    # Token / cost consumption
    tokens_used: int = 0
    cost_usd: float = 0.0

    # Retry behavior
    retry_count: int = 0

    # Human override / edit distance
    human_override: bool = False
    edit_distance: int = 0  # Levenshtein or similar distance if output was modified

    # Resolution depth: steps taken vs. minimum plausible steps
    steps_taken: int = 0
    min_plausible_steps: int = 1  # floor to avoid division by zero

    # Success-quality instrumentation
    task_type: str = "default"
    duration_ms: float = 0.0
    token_cost: float = 0.0
    tool_call_count: int = 0
    clean_success: bool = False

    @property
    def resolution_depth(self) -> float:
        """Score: how many extra steps beyond the minimum plausible path."""
        return self.steps_taken / max(self.min_plausible_steps, 1)

    @property
    def was_modified(self) -> bool:
        return self.human_override or self.edit_distance > 0

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["timestamp"] = self.timestamp.isoformat()
        d["resolution_depth"] = self.resolution_depth
        d["was_modified"] = self.was_modified
        return d


# ---------------------------------------------------------------------------
# Aggregation helpers
# ---------------------------------------------------------------------------

def percentile(values: Iterable[float], q: float) -> float:
    """Linear-interpolated percentile; 0.0 for an empty sequence."""
    vals = sorted(values)
    if not vals:
        return 0.0
    if len(vals) == 1:
        return float(vals[0])
    pos = (len(vals) - 1) * min(max(q, 0.0), 1.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(vals[lo])
    return float(vals[lo] + (vals[hi] - vals[lo]) * (pos - lo))


def mean(values: Iterable[float]) -> float:
    vals = list(values)
    return statistics.fmean(vals) if vals else 0.0


def parse_window(spec: str) -> timedelta:
    """Parse a window spec such as '24h', '7d', '30m'."""
    spec = spec.strip().lower()
    if not spec:
        raise ValueError("empty window spec")
    unit = spec[-1]
    try:
        amount = int(spec[:-1])
    except ValueError as exc:
        raise ValueError(f"invalid window spec: {spec!r}") from exc
    if unit == "m":
        return timedelta(minutes=amount)
    if unit == "h":
        return timedelta(hours=amount)
    if unit == "d":
        return timedelta(days=amount)
    raise ValueError(f"unknown window unit in {spec!r}")


# ---------------------------------------------------------------------------
# Quality store (metrics/quality.jsonl)
# ---------------------------------------------------------------------------

def append_quality_record(record: TaskMetrics, p90_by_type: Optional[Dict[str, float]] = None) -> None:
    """Append a task record to metrics/quality.jsonl, stamping clean_success."""
    if p90_by_type:
        threshold = p90_by_type.get(record.task_type)
        if threshold is not None:
            record.clean_success = record.success and record.retry_count == 0 \
                and record.duration_ms < threshold
    else:
        record.clean_success = record.success and record.retry_count == 0

    QUALITY_STORE.parent.mkdir(parents=True, exist_ok=True)
    with QUALITY_STORE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record.to_dict(), sort_keys=True) + "\n")


def read_quality_records(path: Path = QUALITY_STORE) -> List[Dict[str, Any]]:
    """Read all quality records; malformed lines are skipped."""
    if not path.exists():
        return []
    out: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def filter_window(records: List[Dict[str, Any]], window: timedelta,
                  now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    now = now or datetime.now(timezone.utc)
    cutoff = now - window
    kept = []
    for rec in records:
        try:
            ts = datetime.fromisoformat(rec["timestamp"])
        except (KeyError, ValueError):
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if ts >= cutoff:
            kept.append(rec)
    return kept


# ---------------------------------------------------------------------------
# Quality aggregation
# ---------------------------------------------------------------------------

def quality_summary(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate clean_success_rate, duration percentiles, cost-per-task per task_type."""
    by_type: Dict[str, List[Dict[str, Any]]] = {}
    for rec in records:
        by_type.setdefault(rec.get("task_type", "default"), []).append(rec)

    per_type: Dict[str, Any] = {}
    for task_type, recs in sorted(by_type.items()):
        durations = [float(r.get("duration_ms", 0.0)) for r in recs]
        costs = [float(r.get("token_cost", 0.0)) for r in recs]
        n = len(recs)
        clean = sum(1 for r in recs if r.get("clean_success"))
        per_type[task_type] = {
            "tasks": n,
            "clean_success_rate": (clean / n) if n else 0.0,
            "duration_p50_ms": percentile(durations, 0.50),
            "duration_p90_ms": percentile(durations, 0.90),
            "duration_p99_ms": percentile(durations, 0.99),
            "cost_per_task_usd": (sum(costs) / n) if n else 0.0,
            "avg_tool_calls": mean([float(r.get("tool_call_count", 0)) for r in recs]),
            "avg_retries": mean([float(r.get("retry_count", 0)) for r in recs]),
        }

    all_durations = [float(r.get("duration_ms", 0.0)) for r in records]
    all_costs = [float(r.get("token_cost", 0.0)) for r