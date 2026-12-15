```python
"""Dashboard: throughput panel.

Adds a `ThroughputWidget` panel exposing four series the existing metrics hide:

  1. tasks/hour over a trailing 24h window
  2. p50 / p95 / p99 task duration
  3. cost-per-task
  4. success rate over a 30-day rolling window

Red-flag rule: warn when p95 duration rises >25% week-over-week even while
success rate stays at 100%.

Wired into the dashboard registry and exposed via:

    system dashboard --widget throughput
"""

from __future__ import annotations

import argparse
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from statistics import median
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------

_REGISTRY: Dict[str, "DashboardPanel"] = {}


class DashboardPanel:
    """Base class for dashboard panels."""

    slug: str = ""
    title: str = ""
    height: int = 240

    def series(self, ctx: "DashboardContext") -> Sequence["Series"]:  # pragma: no cover
        raise NotImplementedError

    def flags(self, ctx: "DashboardContext") -> Sequence["Flag"]:  # pragma: no cover
        return ()

    def render(self, ctx: "DashboardContext") -> str:
        lines = [self.title, "-" * len(self.title)]
        for s in self.series(ctx):
            lines.append(f"  {s.label:<28} {s.summary()}")
        for f in self.flags(ctx):
            lines.append(f"  ! {f.message}")
        return "\n".join(lines)


def register(panel: DashboardPanel) -> DashboardPanel:
    _REGISTRY[panel.slug] = panel
    return panel


def get_panel(slug: str) -> DashboardPanel:
    try:
        return _REGISTRY[slug]
    except KeyError:
        raise KeyError(
            f"unknown dashboard widget {slug!r}; "
            f"available: {', '.join(sorted(_REGISTRY)) or '<none>'}"
        ) from None


# --------------------------------------------------------------------------
# Context / data access
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Series:
    label: str
    unit: str
    points: Sequence[float]

    def summary(self) -> str:
        if not self.points:
            return "no data"
        return (
            f"last={self.points[-1]:.4g} min={min(self.points):.4g} "
            f"max={max(self.points):.4g} n={len(self.points)} {self.unit}"
        )


@dataclass(frozen=True)
class Flag:
    level: str
    message: str


@dataclass
class DashboardContext:
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    tasks: Sequence[Mapping] = field(default_factory=tuple)

    def since(self, days: float) -> datetime:
        return self.now - timedelta(days=days)

    def window(self, days: float) -> List[Mapping]:
        cutoff = self.since(days)
        return [t for t in self.tasks if _ts(t) >= cutoff]


def _ts(task: Mapping) -> datetime:
    v = task["started_at"]
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return datetime.fromtimestamp(float(v), tz=timezone.utc)


def _duration(task: Mapping) -> float:
    return float(task["duration_s"])


def _cost(task: Mapping) -> float:
    return float(task.get("cost", 0.0))


def _ok(task: Mapping) -> bool:
    return bool(task.get("ok", True))


def _pct(values: Sequence[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


# --------------------------------------------------------------------------
# The widget
# --------------------------------------------------------------------------

P95_WOW_THRESHOLD = 0.25


class ThroughputWidget(DashboardPanel):
    slug = "throughput"
    title = "Throughput (24h rate, duration tails, cost, 30d success)"
    height = 320

    def series(self, ctx: DashboardContext) -> Sequence[Series]:
        day = ctx.window(1)
        month = ctx.window(30)

        rates = self._tasks_per_hour(day)
        durations = [_duration(t) for t in day]
        costs = [_cost(t) for t in day]
        successes = [1.0 if _ok(t) else 0.0 for t in month]

        return (
            Series("tasks/hour (24h)", "/h", rates),
            Series(
                "duration p50/p95/p99",
                "s",
                [
                    _pct(durations, 0.50),
                    _pct(durations, 0.95),
                    _pct(durations, 0.99),
                ],
            ),
            Series(
                "cost-per-task",
                "USD",
                [sum(costs) / len(costs)] if costs else [0.0],
            ),
            Series(
                "success rate (30d)",
                "%",
                [100.0 * sum(successes) / len(successes)] if successes else [0.0],
            ),
        )

    def flags(self, ctx: DashboardContext) -> Sequence[Flag]:
        prev = [_duration(t) for t in self._between(ctx, 14, 7)]
        cur = [_duration(t) for t in self._between(ctx, 7, 0)]
        if not prev or not cur:
            return ()

        p95_prev, p95_cur = _pct(prev, 0.95), _pct(cur, 0.95)
        if p95_prev <= 0:
            return ()

        growth = (p95_cur - p95_prev) / p95_prev
        month = ctx.window(30)
        success = (
            sum(1.0 if _ok(t) else 0.0 for t in month) / len(month) if month else 1.0
        )

        if growth > P95_WOW_THRESHOLD:
            note = "success still 100%" if success >= 1.0 else f"success {success:.1%}"
            return (
                Flag(
                    "warn",
                    f"p95 duration +{growth:.0%} week-over-week "
                    f"({p95_prev:.1f}s -> {p95_cur:.1f}s), {note}",
                ),
            )
        return ()

    # helpers

    def _between(self, ctx: DashboardContext, lo_days: float, hi_days: float):
        return [
            t
            for t in ctx.tasks
            if ctx.since(hi_days) <= _ts(t) < ctx.since(lo_days)
        ]

    def _tasks_per_hour(self, day: Sequence[Mapping]) -> List[float]:
        if not day:
            return []
        start = min(_ts(t) for t in day)
        end = max(_ts(t) for t in day)
        span_h = max((end - start).total_seconds() / 3600.0, 1e-9)
        buckets = max(1, min(24, int(span_h)))
        counts = [0] * buckets
        for t in day:
            idx = min(buckets - 1, int(((_ts(t) - start).total_seconds() / 3600.0)))
            counts[idx] += 1
        return [c / (span_h / buckets) for c in counts]


register(ThroughputWidget())

# --------------------------------------------------------------------------
# CLI shortcut: system dashboard --widget throughput
# --------------------------------------------------------------------------

