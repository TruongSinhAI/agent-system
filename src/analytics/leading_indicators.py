"""Leading-indicator health analytics.

Computes non-binary health signals that a 100% / 0-failure dashboard cannot
express:

* p50 / p95 latency per task type
* retry-count distribution
* token cost per task
* tool-error rate (soft failures that were recovered)
* near-miss flag: a task that succeeded only after >= 1 retry, or that
  exceeded 2x the median latency for its task type

Exposed as ``analytics health --window 7d`` and rendered as a dashboard
widget with sparklines beside the existing success-rate tile.
"""

from __future__ import annotations

import argparse
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Mapping, Optional, Sequence

SPARKLINE_RAMP = " .:-=+*#%@"


# --------------------------------------------------------------------------
# records
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskRecord:
    """One executed task as observed by the runner."""

    task_id: str
    task_type: str
    started_at: datetime
    duration_ms: float
    retries: int
    tokens_in: int
    tokens_out: int
    tool_errors: int
    tool_calls: int
    succeeded: bool


@dataclass
class HealthSnapshot:
    """Aggregated leading indicators over a time window."""

    window: str
    started_at: datetime
    ended_at: datetime
    task_count: int
    latency_p50_by_type: Dict[str, float] = field(default_factory=dict)
    latency_p95_by_type: Dict[str, float] = field(default_factory=dict)
    latency_median_by_type: Dict[str, float] = field(default_factory=dict)
    retry_distribution: Counter = field(default_factory=Counter)
    token_cost_per_task: float = 0.0
    token_cost_by_type: Dict[str, float] = field(default_factory=dict)
    tool_error_rate: float = 0.0
    near_miss_count: int = 0
    near_miss_rate: float = 0.0
    near_miss_ids: List[str] = field(default_factory=list)
    sparklines: Dict[str, List[float]] = field(default_factory=dict)


# --------------------------------------------------------------------------
# window parsing
# --------------------------------------------------------------------------

_WINDOW_UNITS = {"h": timedelta(hours=1), "d": timedelta(days=1), "w": timedelta(weeks=1)}


def parse_window(spec: str) -> timedelta:
    """Parse ``7d`` / ``36h`` / ``2w`` into a duration."""
    text = spec.strip().lower()
    if not text or text[-1] not in _WINDOW_UNITS:
        raise ValueError(f"invalid window {spec!r}; expected e.g. 7d, 36h, 2w")
    try:
        magnitude = int(text[:-1])
    except ValueError as exc:
        raise ValueError(f"invalid window {spec!r}") from exc
    if magnitude <= 0:
        raise ValueError(f"invalid window {spec!r}; magnitude must be positive")
    return magnitude * _WINDOW_UNITS[text[-1]]


# --------------------------------------------------------------------------
# statistics helpers
# --------------------------------------------------------------------------


def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile; 0.0 for an empty sequence."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * (pct / 100.0)
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    frac = pos - low
    return float(ordered[low] + (ordered[high] - ordered[low]) * frac)


def _mean(values: Iterable[float]) -> float:
    seq = list(values)
    return sum(seq) / len(seq) if seq else 0.0


# --------------------------------------------------------------------------
# computation
# --------------------------------------------------------------------------


def compute_health(
    records: Sequence[TaskRecord],
    window: str,
    *,
    now: Optional[datetime] = None,
) -> HealthSnapshot:
    """Aggregate ``records`` into a :class:`HealthSnapshot`."""
    end = now or datetime.now(timezone.utc)
    span = parse_window(window)
    start = end - span

    in_window = [r for r in records if start <= r.started_at <= end]

    latencies_by_type: Dict[str, List[float]] = defaultdict(list)
    tokens_by_type: Dict[str, List[float]] = defaultdict(list)
    retry_dist: Counter = Counter()
    near_miss_ids: List[str] = []
    tool_errors = 0
    tool_calls = 0

    for rec in in_window:
        latencies_by_type[rec.task_type].append(float(rec.duration_ms))
        tokens_by_type[rec.task_type].append(float(rec.tokens_in + rec.tokens_out))
        retry_dist[rec.retries] += 1
        tool_errors += rec.tool_errors
        tool_calls += rec.tool_calls

    medians = {t: float(statistics.median(v)) for t, v in latencies_by_type.items() if v}

    for rec in in_window:
        median = medians.get(rec.task_type, 0.0)
        slow = median > 0 and rec.duration_ms > 2 * median
        if rec.retries >= 1 or slow:
            near_miss_ids.append(rec.task_id)

    total_tasks = len(in_window)
    total_tokens = sum(r.tokens_in + r.tokens_out for r in in_window)
    all_latencies = [float(r.duration_ms) for r in in_window]

    snapshot = HealthSnapshot(
        window=window,
        started_at=start,
        ended_at=end,
        task_count=total_tasks,
        latency_p50_by_type={t: percentile(v, 50) for t, v in latencies_by_type.items()},
        latency_p95_by_type={t: percentile(v, 95) for t, v in latencies_by_type.items()},
        latency_median_by_type=medians,
        retry_distribution=retry_dist,
        token_cost_per_task=_mean(
            [r.tokens_in + r.tokens_out for r in in_window]
        ),
        token_cost_by_type={t: _mean(v) for t, v in tokens_by_type.items()},
        tool_error_rate=(tool_errors / tool_calls) if tool_calls else 0.0,
        near_miss_count=len(near_miss_ids),
        near_miss_rate=(len(near_miss_ids) / total_tasks) if total_tasks else 0.0,
        near_miss_ids=near_miss_ids,
    )

    snapshot.sparklines = {
        "latency_p95": [
            snapshot.latency_p95_by_type[t] for t in sorted(snapshot.latency_p95_by_type)
        ],
        "retries": [retry_dist[k] for k in sorted(retry_dist)],
        "token_cost": [
            snapshot.token_cost_by_type[t] for t in sorted(snapshot.token_cost_by_type)
        ],
        "tool_error_rate": [snapshot.tool_error_rate],
        "near_miss": [snapshot.near_miss_rate],
    }
    return snapshot


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------


def sparkline(values: Sequence[float], width: int = 12) -> str:
    """Render ``values`` as a fixed-width Unicode sparkline."""
    if not values:
        return "".join(" " for _ in range(width))
    peak = max(values)
    if peak <= 0:
        return "".join(SPARKLINE_RAMP[0] for _ in range(width))
    out: List[str] = []
    for i in range(width):
        idx = int(i * (len(values) - 1) / max(width - 1, 1))
        level = int(values[idx] / peak * (len(SPARKLINE_RAMP) - 1))
        out.append(SPARKLINE_RAMP[level])
    return "".join(out)


def