```python
"""metrics.py — task metrics record, derived metrics, CLI and dashboard widget.

Extends the previous binary success flag into a full per-task metrics record:

    duration_ms, p50_latency_ms, p95_latency_ms, token_in, token_out,
    cost_usd, retry_count, tool_call_count, kb_entries_retrieved

plus the derived metric:

    kb_hit_rate = tasks where a retrieved entry was actually cited in the
                  final output / tasks that retrieved something

All fields are exposed by `status --window 7d` and by the dashboard widget,
which renders three sparklines: throughput, p95 latency and kb_hit_rate.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Mapping, Sequence

SCHEMA_VERSION = 2  # v1 was the binary success flag only

# --------------------------------------------------------------------------
# Per-task metrics record
# --------------------------------------------------------------------------


@dataclass
class TaskMetrics:
    """One record per completed task. Replaces the old `success: bool`."""

    task_id: str
    ts: float  # unix epoch, UTC
    success: bool

    duration_ms: int = 0
    p50_latency_ms: int = 0
    p95_latency_ms: int = 0
    token_in: int = 0
    token_out: int = 0
    cost_usd: float = 0.0
    retry_count: int = 0
    tool_call_count: int = 0
    kb_entries_retrieved: int = 0

    # Set by the retrieval/citation pass; drives kb_hit_rate.
    kb_entries_cited: int = 0

    def __post_init__(self) -> None:
        if self.kb_entries_cited > self.kb_entries_retrieved:
            # A citation cannot outlive the retrieval that produced it.
            self.kb_entries_cited = self.kb_entries_retrieved

    @property
    def retrieved_anything(self) -> bool:
        return self.kb_entries_retrieved > 0

    @property
    def kb_hit(self) -> bool:
        """True when a retrieved entry was actually cited in the final output."""
        return self.retrieved_anything and self.kb_entries_cited > 0

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_json(cls, line: str) -> "TaskMetrics":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in json.loads(line).items() if k in known})


# --------------------------------------------------------------------------
# Derived metrics
# --------------------------------------------------------------------------


@dataclass
class WindowMetrics:
    window: str
    tasks: int
    success_rate: float
    throughput_per_hour: float
    duration_ms_p50: float
    duration_ms_p95: float
    latency_p50_ms: float
    latency_p95_ms: float
    token_in: int
    token_out: int
    cost_usd: float
    retry_count: int
    tool_call_count: int
    kb_entries_retrieved: int
    kb_retrieving_tasks: int
    kb_hit_rate: float | None  # None when no task retrieved anything


def _pct(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(ordered[int(pos)])
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo))


def derive(records: Sequence[TaskMetrics], window: str) -> WindowMetrics:
    """Aggregate a record set into window-level metrics.

    kb_hit_rate is a ratio of *tasks*, not of entries:
        numerator   = tasks with kb_entries_cited > 0
        denominator = tasks with kb_entries_retrieved > 0
    """
    if not records:
        return WindowMetrics(
            window=window,
            tasks=0,
            success_rate=0.0,
            throughput_per_hour=0.0,
            duration_ms_p50=0.0,
            duration_ms_p95=0.0,
            latency_p50_ms=0.0,
            latency_p95_ms=0.0,
            token_in=0,
            token_out=0,
            cost_usd=0.0,
            retry_count=0,
            tool_call_count=0,
            kb_entries_retrieved=0,
            kb_retrieving_tasks=0,
            kb_hit_rate=None,
        )

    durations = [r.duration_ms for r in records]
    p50s = [r.p50_latency_ms for r in records]
    p95s = [r.p95_latency_ms for r in records]

    retrieving = [r for r in records if r.retrieved_anything]
    hits = [r for r in retrieving if r.kb_hit]

    span_hours = 0.0
    if len(records) > 1:
        span_s = max(r.ts for r in records) - min(r.ts for r in records)
        span_hours = max(span_s / 3600.0, 1e-9)

    return WindowMetrics(
        window=window,
        tasks=len(records),
        success_rate=sum(1 for r in records if r.success) / len(records),
        throughput_per_hour=(len(records) / span_hours) if span_hours else float(len(records)),
        duration_ms_p50=_pct(durations, 0.50),
        duration_ms_p95=_pct(durations, 0.95),
        latency_p50_ms=statistics.median(p50s) if p50s else 0.0,
        latency_p95_ms=_pct(p95s, 0.95),
        token_in=sum(r.token_in for r in records),
        token_out=sum(r.token_out for r in records),
        cost_usd=round(sum(r.cost_usd for r in records), 6),
        retry_count=sum(r.retry_count for r in records),
        tool_call_count=sum(r.tool_call_count for r in records),
        kb_entries_retrieved=sum(r.kb_entries_retrieved for r in records),
        kb_retrieving_tasks=len(retrieving),
        kb_hit_rate=(len(hits) / len(retrieving)) if retrieving else None,
    )


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

WINDOWS = {
    "1h": 3600,
    "24h": 86400,
    "7d": 7 * 86400,
    "30d": 30 * 86400,
}


class MetricsStore:
    """Append-only JSONL store of TaskMetrics records."""

    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self.path = Path(path or os.environ.get("METRICS_PATH", "metrics.jsonl"))

    def append(self, record: TaskMetrics) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(record.to_json() + "\n")

    def iter_since(self, seconds: float) -> Iterator[TaskMetrics]:
        cutoff = time.time() - seconds
        if not self.path.exists():
            return
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = TaskMetrics.from_json(line)
                except (ValueError, TypeError):
                    continue
                if rec