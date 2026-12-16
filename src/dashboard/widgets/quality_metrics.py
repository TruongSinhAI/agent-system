```python
"""src/dashboard/widgets/quality_metrics.py

QualityMetricsWidget
====================

Replaces the bare "success rate" readout that used to live in the operations
dashboard with a five-panel quality view:

  1. 7-day task volume sparkline
  2. First-attempt success vs. retry-count distribution
  3. p50 / p95 task latency
  4. Token / cost per task trend
  5. Knowledge base growth curve + top-reused entries

Registration (src/dashboard/layout.py)::

    from src.dashboard.widgets.quality_metrics import QualityMetricsWidget

    TABS.append(
        Tab(
            id="quality",
            label="Quality",
            widgets=[
                QualityMetricsWidget(
                    window_days=7,
                    latency_buckets=(50, 95),
                    cost_currency="USD",
                ),
            ],
        )
    )
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import median
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


# --------------------------------------------------------------------------- #
# Data containers
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class TaskRecord:
    """One executed task as emitted by the task runner."""

    task_id: str
    day: date
    attempts: int
    succeeded: bool
    latency_ms: float
    tokens: int
    cost: float
    kb_entries_used: Tuple[str, ...] = ()


@dataclass(frozen=True)
class KbEntry:
    entry_id: str
    first_seen: date
    reuse_count: int


@dataclass(frozen=True)
class QualitySnapshot:
    """Everything the widget needs to render, precomputed by the collector."""

    volume_by_day: Dict[date, int] = field(default_factory=dict)
    attempts_histogram: Dict[int, int] = field(default_factory=dict)
    first_attempt_success: float = 0.0
    latency_p50: float = 0.0
    latency_p95: float = 0.0
    latency_samples: int = 0
    cost_per_task_by_day: Dict[date, float] = field(default_factory=dict)
    tokens_per_task_by_day: Dict[date, float] = field(default_factory=dict)
    kb_growth: List[Tuple[date, int]] = field(default_factory=list)
    top_reused: List[Tuple[str, int]] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Pure aggregation helpers (no I/O, trivially unit-testable)
# --------------------------------------------------------------------------- #

def _percentile(samples: Sequence[float], pct: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(ordered[lo])
    frac = pos - lo
    return float(ordered[lo] * (1 - frac) + ordered[hi] * frac)


def _sparkline(values: Sequence[float], width: int = 28) -> str:
    ramp = " .:-=+*#%@"
    if not values:
        return "" * width
    peak = max(values)
    if peak <= 0:
        return ramp[0] * width
    out: List[str] = []
    for v in values:
        idx = int(round((v / peak) * (len(ramp) - 1)))
        out.append(ramp[max(0, min(len(ramp) - 1, idx))])
    return "".join(out)


def _bar(fraction: float, width: int = 24) -> str:
    filled = int(round(max(0.0, min(1.0, fraction)) * width))
    return "[" + "#" * filled + "." * (width - filled) + "]"


def build_snapshot(
    tasks: Iterable[TaskRecord],
    kb_entries: Iterable[KbEntry],
    *,
    window_days: int = 7,
    top_n: int = 5,
    today: Optional[date] = None,
) -> QualitySnapshot:
    today = today or date.today()
    cutoff = today - timedelta(days=window_days - 1)

    volume: Dict[date, int] = {}
    cost: Dict[date, float] = {}
    tokens: Dict[date, float] = {}
    attempts: Dict[int, int] = {}
    latencies: List[float] = []
    first_ok = 0
    total = 0
    kb_use: Dict[str, int] = {}

    for t in tasks:
        if t.day < cutoff or t.day > today:
            continue
        total += 1
        volume[t.day] = volume.get(t.day, 0) + 1
        cost[t.day] = cost.get(t.day, 0.0) + t.cost
        tokens[t.day] = tokens.get(t.day, 0.0) + t.tokens
        attempts[t.attempts] = attempts.get(t.attempts, 0) + 1
        latencies.append(t.latency_ms)
        if t.attempts == 1 and t.succeeded:
            first_ok += 1
        for entry in t.kb_entries_used:
            kb_use[entry] = kb_use.get(entry, 0) + 1

    days = [cutoff + timedelta(days=i) for i in range(window_days)]
    cost_per_task = {
        d: (cost[d] / volume[d] if volume.get(d) else 0.0) for d in days
    }
    tokens_per_task = {
        d: (tokens[d] / volume[d] if volume.get(d) else 0.0) for d in days
    }

    kb = sorted(kb_entries, key=lambda e: e.first_seen)
    growth: List[Tuple[date, int]] = []
    running = 0
    for e in kb:
        running += 1
        if e.first_seen >= cutoff:
            growth.append((e.first_seen, running))

    return QualitySnapshot(
        volume_by_day={d: volume.get(d, 0) for d in days},
        attempts_histogram=dict(sorted(attempts.items())),
        first_attempt_success=(first_ok / total) if total else 0.0,
        latency_p50=_percentile(latencies, 50),
        latency_p95=_percentile(latencies, 95),
        latency_samples=len(latencies),
        cost_per_task_by_day=cost_per_task,
        tokens_per_task_by_day=tokens_per_task,
        kb_growth=growth,
        top_reused=sorted(kb_use.items(), key=lambda kv: kv[1], reverse=True)[:top_n],
    )


# --------------------------------------------------------------------------- #
# Widget
# --------------------------------------------------------------------------- #

class QualityMetricsWidget:
    """Five-panel quality view; renders to plain text or to a dict of panels."""

    PANELS = (
        "volume_sparkline",
        "attempt_distribution",
        "latency",
        "cost_trend",
        "knowledge_base",
    )

    def __init__(
        self,
        *,
        window_days: int = 7,
        top_n: int = 5,
        cost_currency: str = "USD",
        sparkline_width: int = 28,
        source: Optional[Callable[[], Tuple[Sequence[TaskRecord], Sequence[KbEntry]]]] = None,
    ) -> None:
        if window_days < 1:
            raise ValueError("window_days must be >= 1")
        self.window_days = window_days
        self.top_n = top_n
        self.cost_currency = cost_currency