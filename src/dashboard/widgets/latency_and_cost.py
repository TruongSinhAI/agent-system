```python
"""Terminal dashboard widget: task duration percentiles, token/cost spend,
slowest task signatures.

Source: task_log.jsonl (one JSON object per line).
Render: inline sparkline + tables in the terminal dashboard.
Expose: JSON at /metrics for external scraping.

Expected log record shape (all fields optional except ts):
    {"ts": 1712345678.9, "task": "ingest", "signature": "ingest:parse:load",
     "duration_ms": 1234.5, "tokens_in": 120, "tokens_out": 40, "cost": 0.0031}
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

LOG_PATH = os.environ.get("TASK_LOG", "task_log.jsonl")
WINDOWS = {"24h": 24 * 3600, "7d": 7 * 86400, "30d": 30 * 86400}
DEFAULT_WINDOW = "24h"
SPARKLINE_WIDTH = 40
SPARK_RAMP = " .:-=+*#%@"
TOP_N = 5


# --------------------------------------------------------------------------- #
# statistics
# --------------------------------------------------------------------------- #
def percentile(values: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile; 0.0 for an empty sample."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = max(0, min(len(ordered) - 1, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return float(ordered[rank])


def sparkline(values: Sequence[float], width: int = SPARKLINE_WIDTH) -> str:
    """Render values as a fixed-width inline sparkline."""
    if not values:
        return ""
    series = list(values)[-width:]
    lo, hi = min(series), max(series)
    span = hi - lo
    cells = []
    for v in series:
        if span <= 0:
            idx = len(SPARK_RAMP) // 2
        else:
            idx = int((v - lo) / span * (len(SPARK_RAMP) - 1))
        cells.append(SPARK_RAMP[idx])
    return "".join(cells)


def human_duration(ms: float) -> str:
    if ms < 1000:
        return f"{ms:.0f}ms"
    if ms < 60_000:
        return f"{ms / 1000:.2f}s"
    return f"{ms / 60_000:.1f}m"


# --------------------------------------------------------------------------- #
# log loading
# --------------------------------------------------------------------------- #
@dataclass
class TaskRecord:
    ts: float
    task: str
    signature: str
    duration_ms: float
    tokens_in: int
    tokens_out: int
    cost: float


def _coerce(record: Dict[str, Any]) -> Optional[TaskRecord]:
    ts = record.get("ts")
    if ts is None:
        return None
    ts = float(ts)
    if ts > 1e11:  # milliseconds
        ts /= 1000.0
    task = str(record.get("task") or record.get("name") or "unknown")
    return TaskRecord(
        ts=ts,
        task=task,
        signature=str(record.get("signature") or task),
        duration_ms=float(record.get("duration_ms") or record.get("duration") or 0.0),
        tokens_in=int(record.get("tokens_in") or record.get("prompt_tokens") or 0),
        tokens_out=int(record.get("tokens_out") or record.get("completion_tokens") or 0),
        cost=float(record.get("cost") or record.get("cost_usd") or 0.0),
    )


def read_records(path: str = LOG_PATH, since: Optional[float] = None) -> List[TaskRecord]:
    """Stream the jsonl log, skipping malformed lines. `since` is an epoch floor."""
    out: List[TaskRecord] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = _coerce(json.loads(line))
                except (ValueError, TypeError):
                    continue
                if rec is None:
                    continue
                if since is not None and rec.ts < since:
                    continue
                out.append(rec)
    except FileNotFoundError:
        return []
    return out


# --------------------------------------------------------------------------- #
# aggregation
# --------------------------------------------------------------------------- #
@dataclass
class WindowStats:
    window: str
    since: float
    now: float
    count: int = 0
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    p99_ms: float = 0.0
    mean_ms: float = 0.0
    max_ms: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    cost: float = 0.0
    buckets: List[float] = field(default_factory=list)  # duration sparkline series
    per_task: Dict[str, Dict[str, float]] = field(default_factory=dict)
    slowest: List[Dict[str, Any]] = field(default_factory=list)


def _bucket_count(window: str) -> int:
    return {"24h": 24, "7d": 28, "30d": 30}.get(window, 24)


def compute_stats(
    records: Sequence[TaskRecord], window: str = DEFAULT_WINDOW, now: Optional[float] = None
) -> WindowStats:
    now = now or time.time()
    span = WINDOWS.get(window, WINDOWS[DEFAULT_WINDOW])
    since = now - span
    in_window = [r for r in records if r.ts >= since]

    stats = WindowStats(window=window, since=since, now=now, count=len(in_window))
    if not in_window:
        return stats

    durations = [r.duration_ms for r in in_window]
    stats.p50_ms = percentile(durations, 50)
    stats.p95_ms = percentile(durations, 95)
    stats.p99_ms = percentile(durations, 99)
    stats.mean_ms = sum(durations) / len(durations)
    stats.max_ms = max(durations)
    stats.tokens_in = sum(r.tokens_in for r in in_window)
    stats.tokens_out = sum(r.tokens_out for r in in_window)
    stats.cost = sum(r.cost for r in in_window)

    # duration sparkline: mean duration per time bucket across the window
    n_buckets = _bucket_count(window)
    bucket_w = span / n_buckets
    sums = [0.0] * n_buckets
    counts = [0] * n_buckets
    for r in in_window:
        idx = min(n_buckets - 1, max(0, int((r.ts - since) / bucket_w)))
        sums[idx] += r.duration_ms
        counts[idx] += 1
    stats.buckets = [sums[i] / counts[i] if counts[i] else 0.0 for i in range(n_buckets)]

    per_task: Dict[str, Dict[str, float]] = defaultdict(
        lambda: {"runs": 0, "p50_ms": 0.0, "p95_ms": 0.0, "tokens": 0, "cost": 0.0}
    )
    by_task: Dict[str, List[float]] = defaultdict(list)
    for r in in_window:
        agg = per_task[r.task]
        agg["runs"] += 1
        agg["tokens"] += r.tokens_in + r.tokens_out
        agg["cost"] += r.cost
        by_task[r.task].append(r.duration_ms)
    for task, agg in per_task.items():