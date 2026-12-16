from __future__ import annotations

"""Task outcome tracking, metrics aggregation and dashboard reporting.

Replaces the previous binary success boolean with a three-part score:

    * outcome   -- pass/fail (plus the four-state reason enum)
    * quality   -- 0.0-1.0, derived from validator/assertion coverage
    * efficiency-- 0.0-1.0, derived from tokens, wall-clock and retries

Each component is persisted as a float in the metrics table alongside the
per-task duration_ms, token_in/token_out, tool_call_count, retry_count and
cost.  Every task is appended to a daily metrics log at ``metrics/daily.jsonl``
which is then aggregated by ``metrics.rolling(window_days=7)`` into

    (success_rate, quality_mean, retry_rate,
     (p50_duration_ms, p95_duration_ms), degraded_rate)

so that a lone 'Success rate: 100.0%' is no longer the only visible signal.

The ``dashboard`` CLI command renders that data twice: a fixed-width terminal
table and a self-contained HTML widget with four panels:

    1. tasks/day trend
    2. p50/p95 latency by task_type
    3. token cost per task_type
    4. knowledge base growth curve

A second metrics layer persists one file per calendar day,
``metrics/day-YYYY-MM-DD.jsonl``, carrying duration_ms, tool_calls_count,
token_in/token_out, retry_count and a 1-5 self-assessed quality score.  It is
surfaced by ``metrics report [--days 7]`` and by the ``SuccessVsEfficiency``
dashboard widget, which plots task volume against median duration and mean
tool_calls per task and flags outliers above 2x the 30-day median duration.
"""

import argparse
import json
import os
import sys
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from html import escape
from pathlib import Path
from typing import Iterable, Sequence

METRICS_DIR = Path("metrics")
DAILY_JSONL = METRICS_DIR / "daily.jsonl"
DASHBOARD_HTML = METRICS_DIR / "dashboard.html"

QUALITY_SCORE_MIN = 1
QUALITY_SCORE_MAX = 5
OUTLIER_MULTIPLIER = 2.0
OUTLIER_WINDOW_DAYS = 30

DEFAULT_ROLLING_WINDOW_DAYS = 7

# Efficiency budget used to normalise wall-clock / token / retry pressure.
EFFICIENCY_TOKEN_BUDGET = 40_000
EFFICIENCY_DURATION_BUDGET_MS = 120_000
EFFICIENCY_RETRY_BUDGET = 3


class Outcome(Enum):
    """Four-state task outcome, collapsed to pass/fail for the score."""

    SUCCESS = "success"
    SUCCESS_WITH_RETRY = "success_with_retry"
    SUCCESS_DEGRADED = "success_degraded"  # fallback path, timeout retry or partial output
    FAILURE = "failure"

    @property
    def succeeded(self) -> bool:
        return self in (
            Outcome.SUCCESS,
            Outcome.SUCCESS_WITH_RETRY,
            Outcome.SUCCESS_DEGRADED,
        )

    @property
    def passed(self) -> bool:
        """Binary pass/fail component of the three-part score."""
        return self.succeeded

    @property
    def degraded(self) -> bool:
        return self is Outcome.SUCCESS_DEGRADED


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


def quality_from_coverage(
    assertions_total: int,
    assertions_passed: int,
    validators_total: int = 0,
    validators_passed: int = 0,
) -> float:
    """Quality component: 0.0-1.0 from validator/assertion coverage."""
    total = max(0, assertions_total) + max(0, validators_total)
    if total == 0:
        return 0.0
    passed = max(0, assertions_passed) + max(0, validators_passed)
    return _clamp(passed / total)


def efficiency_from_usage(
    tokens_in: int,
    tokens_out: int,
    duration_ms: int,
    retry_count: int,
) -> float:
    """Efficiency component: 0.0-1.0 from tokens, wall-clock and retries."""
    tokens = _clamp((tokens_in + tokens_out) / EFFICIENCY_TOKEN_BUDGET)
    duration = _clamp(duration_ms / EFFICIENCY_DURATION_BUDGET_MS)
    retries = _clamp(retry_count / EFFICIENCY_RETRY_BUDGET)
    pressure = (tokens + duration + retries) / 3.0
    return _clamp(1.0 - pressure)


@dataclass
class TaskScore:
    """Three-part score attached to every recorded task."""

    outcome: float  # 1.0 pass / 0.0 fail
    quality: float  # 0.0-1.0 validator/assertion coverage
    efficiency: float  # 0.0-1.0 tokens, wall-clock, retries

    def as_dict(self) -> dict:
        return {
            "outcome": round(self.outcome, 4),
            "quality": round(self.quality, 4),
            "efficiency": round(self.efficiency, 4),
        }


@dataclass
class TaskRecord:
    task_id: str
    task_type: str
    outcome: Outcome
    duration_ms: int
    token_in: int
    token_out: int
    tool_call_count: int
    retry_count: int
    cost: float
    assertions_total: int = 0
    assertions_passed: int = 0
    validators_total: int = 0
    validators_passed: int = 0
    quality_score: int | None = None  # 1-5 self assessment, day file only
    ts: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def score(self) -> TaskScore:
        return TaskScore(
            outcome=1.0 if self.outcome.passed else 0.0,
            quality=quality_from_coverage(
                self.assertions_total,
                self.assertions_passed,
                self.validators_total,
                self.validators_passed,
            ),
            efficiency=efficiency_from_usage(
                self.token_in, self.token_out, self.duration_ms, self.retry_count
            ),
        )

    def as_dict(self) -> dict:
        payload = asdict(self)
        payload["outcome"] = self.outcome.value
        payload["ts"] = self.ts.isoformat()
        payload["score"] = self.score.as_dict()
        return payload


def _percentile(values: Sequence[float], pct: float) -> float:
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


@dataclass
class RollingMetrics:
    window_days: int
    tasks: int
    success_rate: float
    quality_mean: float
    retry_rate: float
    p50_duration_ms: float
    p95_duration_ms: float
    degraded_rate: float

    def as_dict(self) -> dict:
        return {
            "window_days": self.window_days,
            "tasks": self.tasks,
            "success_rate": round(self.success_rate, 4),
            "quality_mean": round(self.quality_mean, 4),
            "retry_rate": round(self.retry_rate, 4),
            "p50_duration_ms": round(self.p50_duration_ms, 2),
            "p95_duration_ms": round(self.p95_duration_ms, 2),
            "degraded_rate": round(self.degraded_rate, 4),
        }


class MetricsStore:
    """Appends task records and aggregates them over a rolling window."""

    def __init__(self, path: Path = DAILY_JSONL) -> None:
        self.path = Path(path)

    def append(self, record: TaskRecord) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
