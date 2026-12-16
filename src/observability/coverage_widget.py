```python
"""Coverage & Leading Indicators dashboard widget.

Renders four metrics that stay meaningful when the failure count is zero:

1. Task-type entropy      - distribution of the 421 tasks across types; any
                            type below a 2% share is flagged under-exercised.
2. KB hit rate            - percentage of tasks that retrieved >= 1 KB entry.
3. Latency p50/p95        - per task type, with 7-day trend arrows.
4. Near-miss count        - tasks needing a retry, a fallback tool, or that
                            exceeded the median duration by more than 2x.

Registered in the dashboard manifest as ``widget:coverage`` and refreshed on
every run.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

WIDGET_ID = "widget:coverage"
TOTAL_TASKS = 421
UNDER_EXERCISED_SHARE = 0.02          # 2% of the task corpus
NEAR_MISS_DURATION_MULTIPLIER = 2.0   # > 2x median duration
TREND_WINDOW_DAYS = 7
TREND_THRESHOLD = 0.05                # 5% relative change counts as a trend

MANIFEST_ENTRY = {
    "id": WIDGET_ID,
    "title": "Coverage & Leading Indicators",
    "component": "CoverageWidget",
    "module": "widgets.coverage",
    "refresh": "every_run",
    "order": 40,
    "collapsible": False,
}


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class TaskRecord:
    task_id: str
    task_type: str
    kb_hits: int
    latency_ms: float
    retries: int = 0
    fallback_tool: bool = False
    failed: bool = False


@dataclass
class TypeCoverage:
    task_type: str
    count: int
    share: float
    p50_ms: float
    p95_ms: float
    trend: str = ""
    under_exercised: bool = False


@dataclass
class CoverageReport:
    entropy_bits: float
    normalized_entropy: float
    type_coverage: list[TypeCoverage] = field(default_factory=list)
    under_exercised: list[str] = field(default_factory=list)
    kb_hit_rate: float = 0.0
    kb_hit_count: int = 0
    near_miss_count: int = 0
    near_miss_breakdown: dict[str, int] = field(default_factory=dict)
    median_duration_ms: float = 0.0
    total_tasks: int = 0


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * q
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return float(ordered[low])
    weight = pos - low
    return float(ordered[low] * (1 - weight) + ordered[high] * weight)


def _median(values: Sequence[float]) -> float:
    return _percentile(values, 0.5)


def _shannon_bits(counts: Iterable[int]) -> float:
    total = sum(counts)
    if total <= 0:
        return 0.0
    return -sum(
        (c / total) * math.log2(c / total) for c in counts if c > 0
    )


def _trend_arrow(current: float, baseline: float) -> str:
    if baseline <= 0:
        return ""
    delta = (current - baseline) / baseline
    if delta > TREND_THRESHOLD:
        return "↑"
    if delta < -TREND_THRESHOLD:
        return "↓"
    return "→"


# --------------------------------------------------------------------------
# Widget
# --------------------------------------------------------------------------

class CoverageWidget:
    """Computes and renders the Coverage & Leading Indicators panel."""

    def __init__(self, history: Mapping[str, Mapping[str, float]] | None = None):
        # history: {task_type: {iso_day: p50_ms}} for the trailing 7 days.
        self._history = dict(history or {})

    # -- computation -------------------------------------------------------

    def compute(self, tasks: Sequence[TaskRecord]) -> CoverageReport:
        by_type: dict[str, list[TaskRecord]] = defaultdict(list)
        for task in tasks:
            by_type[task.task_type].append(task)

        counts = [len(group) for group in by_type.values()]
        entropy_bits = _shannon_bits(counts)
        n_types = max(len(counts), 1)
        normalized = entropy_bits / math.log2(n_types) if n_types > 1 else 0.0

        type_coverage: list[TypeCoverage] = []
        under_exercised: list[str] = []
        for task_type, group in sorted(by_type.items()):
            share = len(group) / TOTAL_TASKS if TOTAL_TASKS else 0.0
            latencies = [t.latency_ms for t in group]
            baseline = self._baseline_p50(task_type)
            entry = TypeCoverage(
                task_type=task_type,
                count=len(group),
                share=share,
                p50_ms=_percentile(latencies, 0.50),
                p95_ms=_percentile(latencies, 0.95),
                trend=_trend_arrow(_percentile(latencies, 0.50), baseline),
                under_exercised=share < UNDER_EXERCISED_SHARE,
            )
            type_coverage.append(entry)
            if entry.under_exercised:
                under_exercised.append(task_type)

        kb_hit_count = sum(1 for t in tasks if t.kb_hits > 0)
        kb_hit_rate = kb_hit_count / len(tasks) if tasks else 0.0

        median_duration = _median([t.latency_ms for t in tasks]) if tasks else 0.0
        near_misses = [
            t for t in tasks
            if t.retries > 0
            or t.fallback_tool
            or (median_duration > 0 and t.latency_ms > median_duration * NEAR_MISS_DURATION_MULTIPLIER)
        ]
        breakdown = {
            "retry": sum(1 for t in near_misses if t.retries > 0),
            "fallback_tool": sum(1 for t in near_misses if t.fallback_tool),
            "slow": sum(
                1 for t in near_misses
                if median_duration > 0 and t.latency_ms > median_duration * NEAR_MISS_DURATION_MULTIPLIER
            ),
        }

        return CoverageReport(
            entropy_bits=entropy_bits,
            normalized_entropy=normalized,
            type_coverage=type_coverage,
            under_exercised=under_exercised,
            kb_hit_rate=kb_hit_rate,
            kb_hit_count=kb_hit_count,
            near_miss_count=len(near_misses),
            near_miss_breakdown=breakdown,
            median_duration_ms=median_duration,
            total_tasks=len(tasks),
        )

    def _baseline_p50(self, task_type: str) -> float:
        days = self._history.get(task_type, {})
        if not days:
            return 0.0
        recent = sorted(days.items())[-TREND_WINDOW_DAYS:]
        values = [v for _, v in recent]
        return sum(values) / len(values) if values else 0.0

    # -- rendering ---------------------------------------------------------

    def render(self, tasks: Sequence[TaskRecord]) -> str:
        report = self.compute(tasks)
        lines = [
            f"Coverage & Leading Indicators ({report.total_tasks}/{