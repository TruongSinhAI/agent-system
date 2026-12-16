"""
Telemetry layer + dashboard widget for task execution metrics.

Collects p50/p95/p99 duration_ms, token counts and cost_usd per task_type into a
rolling 7-day window, renders a three-panel dashboard widget, and exposes the
backing endpoint GET /metrics/summary?window=7d.
"""

from __future__ import annotations

import math
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Callable, Deque, Dict, Iterable, List, Optional, Sequence

WINDOW_SECONDS = 7 * 24 * 60 * 60
BUCKET_SECONDS = 3600  # 1h buckets -> 168 buckets per 7d window
QUALITY_THRESHOLD = 0.70
COST_WOW_RISE_PCT = 20.0


# --------------------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskRecord:
    task_type: str
    duration_ms: float
    tokens_in: int
    tokens_out: int
    cost_usd: float
    quality_score: float
    success: bool
    ts: float = field(default_factory=time.time)

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out


# --------------------------------------------------------------------------------------
# Rolling window
# --------------------------------------------------------------------------------------


class RollingWindow:
    """Time-bucketed rolling window with automatic expiry of stale buckets."""

    def __init__(self, window_seconds: int = WINDOW_SECONDS,
                 bucket_seconds: int = BUCKET_SECONDS) -> None:
        self.window_seconds = window_seconds
        self.bucket_seconds = bucket_seconds
        self._buckets: Deque[tuple[int, List[TaskRecord]]] = deque()
        self._lock = threading.Lock()

    def _bucket_index(self, ts: float) -> int:
        return int(ts // self.bucket_seconds)

    def add(self, record: TaskRecord) -> None:
        idx = self._bucket_index(record.ts)
        with self._lock:
            self._evict()
            if self._buckets and self._buckets[-1][0] == idx:
                self._buckets[-1][1].append(record)
            else:
                self._buckets.append((idx, [record]))

    def _evict(self, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        cutoff = int((now - self.window_seconds) // self.bucket_seconds)
        while self._buckets and self._buckets[0][0] <= cutoff:
            self._buckets.popleft()

    def records(self, now: Optional[float] = None) -> List[TaskRecord]:
        with self._lock:
            self._evict(now)
            out: List[TaskRecord] = []
            for _, recs in self._buckets:
                out.extend(recs)
            return out

    def extend(self, records: Iterable[TaskRecord]) -> None:
        for r in records:
            self.add(r)


# --------------------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------------------


def percentile(values: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile; returns 0.0 for empty input."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = max(0, min(len(ordered) - 1,
                      math.ceil(pct / 100.0 * len(ordered)) - 1))
    return float(ordered[rank])


@dataclass
class TaskTypeStats:
    task_type: str
    count: int
    p50_duration_ms: float
    p95_duration_ms: float
    p99_duration_ms: float
    tokens: int
    cost_usd: float
    cost_per_task: float
    cost_per_task_prev: float
    cost_wow_change_pct: Optional[float]
    silent_failures: int


@dataclass
class Summary:
    window: str
    generated_at: float
    task_types: List[TaskTypeStats]
    totals: Dict[str, float]
    sparkline: Dict[str, List[float]]
    cost_trend: Dict[str, List[float]]
    silent_failures: List[Dict[str, object]]


def _split_halves(records: Sequence[TaskRecord]) -> tuple[List[TaskRecord], List[TaskRecord]]:
    """Split a 7d window into the most recent 3.5d and the preceding 3.5d."""
    if not records:
        return [], []
    midpoint = max(r.ts for r in records) - (WINDOW_SECONDS / 2.0)
    recent = [r for r in records if r.ts >= midpoint]
    prior = [r for r in records if r.ts < midpoint]
    return recent, prior


def build_summary(window: RollingWindow, window_label: str = "7d") -> Summary:
    records = window.records()
    by_type: Dict[str, List[TaskRecord]] = defaultdict(list)
    for r in records:
        by_type[r.task_type].append(r)

    stats: List[TaskTypeStats] = []
    sparkline: Dict[str, List[float]] = {}
    cost_trend: Dict[str, List[float]] = {}
    silent: List[Dict[str, object]] = []

    for task_type in sorted(by_type):
        recs = by_type[task_type]
        durations = [r.duration_ms for r in recs]
        total_tokens = sum(r.tokens for r in recs)
        total_cost = sum(r.cost_usd for r in recs)
        count = len(recs)

        recent, prior = _split_halves(recs)
        recent_cost = sum(r.cost_usd for r in recent)
        prior_cost = sum(r.cost_usd for r in prior)
        recent_n = max(1, len(recent))
        prior_n = max(1, len(prior))
        cpt_recent = recent_cost / recent_n
        cpt_prior = prior_cost / prior_n
        wow = None
        if prior and prior_cost > 0:
            wow = ((cpt_recent - cpt_prior) / cpt_prior) * 100.0

        stats.append(TaskTypeStats(
            task_type=task_type,
            count=count,
            p50_duration_ms=percentile(durations, 50),
            p95_duration_ms=percentile(durations, 95),
            p99_duration_ms=percentile(durations, 99),
            tokens=total_tokens,
            cost_usd=round(total_cost, 6),
            cost_per_task=round(cpt_recent, 6),
            cost_per_task_prev=round(cpt_prior, 6),
            cost_wow_change_pct=None if wow is None else round(wow, 2),
            silent_failures=sum(1 for r in recs
                                if r.success and r.quality_score < QUALITY_THRESHOLD),
        ))

        # Daily p95 duration sparkline (7 points) and daily cost-per-task trend.
        spark: List[float] = []
        trend: List[float] = []
        for day in range(7):
            lo = max(r.ts for r in recs) - (7 - day) * 86400
            hi = lo + 86400
            slice_recs = [r for r in recs if lo <= r.ts < hi]
            spark.append(round(percentile([r.duration_ms for r in slice_recs], 95), 2))
            n = max(1, len(slice_recs))
            trend.append(round(sum(r.cost_usd for r in slice_recs) / n, 6))
        sparkline[task_type] = spark
        cost_trend[task_type] = trend

        for r in recs:
            if r.success and r.quality_score < QUALITY_THRESHOLD:
                silent.append({
                    "task_type": task_type,
                    "quality_score": r.quality_score,
                    "duration_ms": r.duration_ms,
                    "ts": r.ts,
                })

    silent.sort(key=lambda d: d["quality_score"])

    totals = {
        "tasks": float(len(records)),
        "tokens": float(sum(r.tokens for