```python
"""Learning Loop dashboard widget + metrics API.

Panels
------
1. ``kb_growth``          -- KB entries/day sparkline (30d) with retrieval
                             hit-rate overlaid on the same axis.
2. ``cost_per_task``      -- tokens and wall-clock per task, split by task
                             type, with a trend so efficiency gains are
                             *measured*, not assumed.
3. ``top_reused_entries`` -- top-5 most reused KB entries.
4. ``top_kb_gaps``        -- top-5 most frequent KB gaps (questions the KB
                             could not answer).
5. ``reuse_ratio``        -- headline metric: tasks that used >=1 KB entry /
                             total tasks. Target: > 40% within 30 days.

The exact same payload is served by ``GET /metrics/learning_loop`` so external
alerting can poll it without scraping the dashboard.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Literal, Optional, Sequence

from fastapi import APIRouter, Query

# --------------------------------------------------------------------------
# Tunables
# --------------------------------------------------------------------------

DEFAULT_WINDOW_DAYS = 30
REUSE_RATIO_TARGET = 0.40
REUSE_RATIO_DEADLINE_DAYS = 30
SPARKLINE_BUCKETS = 30  # one bucket per day
TOP_N_ENTRIES = 5
TOP_N_GAPS = 5


# --------------------------------------------------------------------------
# Payload models (plain dataclasses -> JSON friendly, no ORM leakage)
# --------------------------------------------------------------------------


@dataclass
class SparklinePoint:
    """One day bucket. ``count`` feeds the sparkline, ``hit_rate`` the overlay."""

    date: str  # ISO-8601 (YYYY-MM-DD)
    entries_created: int
    cumulative_entries: int
    retrievals: int
    retrieval_hits: int
    hit_rate: Optional[float]  # None when retrievals == 0 (no divide-by-zero)


@dataclass
class KbGrowthPanel:
    window_days: int = DEFAULT_WINDOW_DAYS
    series: List[SparklinePoint] = field(default_factory=list)
    entries_added_total: int = 0
    entries_per_day_avg: float = 0.0
    hit_rate_latest: Optional[float] = None
    hit_rate_window_avg: Optional[float] = None
    hit_rate_trend: float = 0.0  # delta of 7d-avg vs prior 7d-avg


@dataclass
class CostTrend:
    """Half-over-half comparison so 'is it getting cheaper?' has an answer."""

    first_half: float
    second_half: float
    delta_abs: float
    delta_pct: Optional[float]  # None when first_half == 0
    direction: Literal["improving", "worsening", "flat", "unknown"]


@dataclass
class CostPerTaskByType:
    task_type: str
    tasks: int
    tokens_total: int
    wall_clock_seconds_total: float
    tokens_per_task: float
    wall_clock_seconds_per_task: float
    token_trend: CostTrend
    wall_clock_trend: CostTrend


@dataclass
class CostPerTaskPanel:
    window_days: int = DEFAULT_WINDOW_DAYS
    by_task_type: List[CostPerTaskByType] = field(default_factory=list)
    overall_tokens_per_task: float = 0.0
    overall_wall_clock_seconds_per_task: float = 0.0
    overall_token_trend: CostTrend = field(
        default_factory=lambda: CostTrend(0.0, 0.0, 0.0, None, "unknown")
    )
    overall_wall_clock_trend: CostTrend = field(
        default_factory=lambda: CostTrend(0.0, 0.0, 0.0, None, "unknown")
    )


@dataclass
class ReusedEntry:
    entry_id: str
    title: str
    uses: int
    distinct_tasks: int
    last_used: Optional[str]  # ISO timestamp


@dataclass
class KbGap:
    gap_id: str
    query: str
    occurrences: int
    distinct_tasks: int
    first_seen: str
    last_seen: str
    status: str = "open"  # open | queued | authored


@dataclass
class ReuseRatio:
    tasks_total: int
    tasks_using_kb: int
    reuse_ratio: float
    target: float = REUSE_RATIO_TARGET
    target_deadline_days: int = REUSE_RATIO_DEADLINE_DAYS
    days_since_program_start: int = 0
    days_remaining: int = 0
    on_track: bool = False
    projected_ratio_30d: Optional[float] = None
    required_ratio_to_hit_target: Optional[float] = None


@dataclass
class LearningLoopMetrics:
    generated_at: str
    window_days: int
    kb_growth: KbGrowthPanel
    cost_per_task: CostPerTaskPanel
    top_reused_entries: List[ReusedEntry]
    top_kb_gaps: List[KbGap]
    reuse_ratio: ReuseRatio
    alerts: List[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# Data access
# --------------------------------------------------------------------------
# The functions below are the only seam that touches storage. Swap the bodies
# for real queries (SQLAlchemy / SQL / warehouse view) without touching the
# panel maths or the route.


def fetch_kb_entries_created_since(since: dt.datetime) -> Sequence[Dict[str, Any]]:
    """Rows: {id, title, created_at}."""
    raise NotImplementedError


def fetch_retrieval_events_since(since: dt.datetime) -> Sequence[Dict[str, Any]]:
    """Rows: {entry_id|None, hit: bool, created_at}."""
    raise NotImplementedError


def fetch_tasks_since(since: dt.datetime) -> Sequence[Dict[str, Any]]:
    """Rows: {id, task_type, created_at, tokens_used, wall_clock_seconds,
              kb_entry_ids: [str, ...]}."""
    raise NotImplementedError


def fetch_kb_usage_counts(since: dt.datetime) -> Sequence[Dict[str, Any]]:
    """Rows: {entry_id, title, uses, distinct_tasks, last_used}."""
    raise NotImplementedError


def fetch_kb_gaps(since: dt.datetime) -> Sequence[Dict[str, Any]]:
    """Rows: {gap_id, query, occurrences, distinct_tasks, first_seen,
              last_seen, status}."""
    raise NotImplementedError


def program_start_date() -> dt.date:
    """Date the learning-loop program (KB + gap capture) went live."""
    raise NotImplementedError


# --------------------------------------------------------------------------
# Panel builders
# --------------------------------------------------------------------------


def _day_key(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).date().isoformat()


def _safe_ratio(numerator: float, denominator: float