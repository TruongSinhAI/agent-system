"""Latency & Volume Distribution dashboard widget.

Replaces the previous single-number view (total tasks, success %).

Renders:
  (a) hourly task-count histogram for the last 24h and the last 7d;
  (b) p50 / p95 / p99 duration per top-5 task types, sourced from the
      duration fields recorded in the knowledge base;
  (c) a "learned coverage" gauge = KB entries / distinct task_types;
  (d) a verified_rate line.

Backed by ``dashboard/data_source.py`` (``KnowledgeDataSource``) which reads
``knowledge/entries/INDEX.jsonl`` and ``metrics/rollups/*.json``.  Rollups are
produced by the 5-minute rollup writer in ``core/metrics.py``
(``RollupWriter``).  ``--alert p95>5000ms`` appends breaches to ``alerts.log``.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

KB_INDEX = os.path.join("knowledge", "entries", "INDEX.jsonl")
ROLLUP_GLOB = os.path.join("metrics", "rollups", "*.json")
ALERTS_LOG = "alerts.log"
TOP_N_TASK_TYPES = 5
ROLLUP_INTERVAL_SECONDS = 5 * 60


# --------------------------------------------------------------------------
# (a) hourly histogram
# --------------------------------------------------------------------------
@dataclass
class Histogram:
    buckets: List[Tuple[datetime, int]] = field(default_factory=list)

    def total(self) -> int:
        return sum(count for _, count in self.buckets)

    def render(self, width: int = 48) -> str:
        peak = max((count for _, count in self.buckets), default=0) or 1
        lines = []
        for stamp, count in self.buckets:
            bar = "#" * max(0, round(width * count / peak))
            lines.append(f"{stamp:%m-%d %H:00} | {bar} {count}")
        return "\n".join(lines)


def hourly_histogram(rollups: Sequence[dict], hours: int) -> Histogram:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    counts: Dict[datetime, int] = {}
    for rollup in rollups:
        stamp = _parse_ts(rollup.get("ts"))
        if stamp is None or stamp < cutoff:
            continue
        bucket = stamp.replace(minute=0, second=0, microsecond=0)
        counts[bucket] = counts.get(bucket, 0) + int(rollup.get("tasks", 0))
    span = max(1, hours)
    buckets = [(cutoff + timedelta(hours=i), counts.get(cutoff + timedelta(hours=i), 0))
               for i in range(span + 1)]
    return Histogram(buckets=buckets)


# --------------------------------------------------------------------------
# (b) p50 / p95 / p99 per top-5 task types
# --------------------------------------------------------------------------
@dataclass
class DurationStats:
    task_type: str
    p50: float
    p95: float
    p99: float
    samples: int

    def render(self) -> str:
        return (f"{self.task_type:<24} p50={self.p50:8.0f}ms  "
                f"p95={self.p95:8.0f}ms  p99={self.p99:8.0f}ms  n={self.samples}")


def percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (len(ordered) - 1) * pct / 100.0
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    frac = rank - low
    return ordered[low] * (1 - frac) + ordered[high] * frac


def duration_stats(entries: Sequence[dict], top_n: int = TOP_N_TASK_TYPES) -> List[DurationStats]:
    by_type: Dict[str, List[float]] = {}
    for entry in entries:
        durations = _durations(entry)
        task_type = entry.get("task_type") or "unknown"
        if durations:
            by_type.setdefault(task_type, []).extend(durations)
    ranked = sorted(by_type.items(), key=lambda kv: len(kv[1]), reverse=True)[:top_n]
    return [
        DurationStats(
            task_type=task_type,
            p50=percentile(values, 50),
            p95=percentile(values, 95),
            p99=percentile(values, 99),
            samples=len(values),
        )
        for task_type, values in ranked
    ]


def _durations(entry: dict) -> List[float]:
    """Read every duration field the KB records (ms)."""
    out: List[float] = []
    for key in ("duration_ms", "p50_ms", "p95_ms", "p99_ms", "latency_ms"):
        value = entry.get(key)
        if isinstance(value, (int, float)) and value >= 0:
            out.append(float(value))
    for key in ("durations_ms", "samples_ms"):
        value = entry.get(key)
        if isinstance(value, list):
            out.extend(float(v) for v in value if isinstance(v, (int, float)) and v >= 0)
    return out


# --------------------------------------------------------------------------
# (c) learned coverage gauge, (d) verified_rate line
# --------------------------------------------------------------------------
def learned_coverage(entries: Sequence[dict]) -> float:
    distinct = {e.get("task_type") for e in entries if e.get("task_type")}
    if not distinct:
        return 0.0
    return min(1.0