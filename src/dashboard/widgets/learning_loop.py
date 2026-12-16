"""
Learning Loop Health dashboard widget.

Renders four headline numbers plus a 7-day sparkline for the self-improving
knowledge loop:

  1. KB entries added today vs. pruned today          (net growth)
  2. Retrieval hit rate = tasks with non-empty <prior_runs> / total tasks
  3. Median reuse count per KB entry
  4. p95 task duration trend (today vs. trailing 7-day baseline)

A widget is flagged red when either:
  * hit rate < 20% for 3 consecutive days, or
  * KB grew for 7 consecutive days with zero retrievals in that window.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Iterable, Protocol, Sequence

SPARKLINE_BUCKETS = 7
HIT_RATE_FLOOR = 0.20
CONSECUTIVE_LOW_HIT_DAYS = 3
STAGNANT_GROWTH_DAYS = 7


# --------------------------------------------------------------------------
# Data contracts
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class DayStats:
    """Per-day rollup consumed by the widget."""

    day: date
    tasks_total: int
    tasks_with_prior_runs: int
    kb_added: int
    kb_pruned: int
    kb_retrievals: int
    durations_ms: Sequence[float] = field(default_factory=tuple)

    @property
    def hit_rate(self) -> float:
        if self.tasks_total == 0:
            return 0.0
        return self.tasks_with_prior_runs / self.tasks_total

    @property
    def net_kb_growth(self) -> int:
        return self.kb_added - self.kb_pruned

    @property
    def p95_duration_ms(self) -> float:
        if not self.durations_ms:
            return 0.0
        ordered = sorted(self.durations_ms)
        idx = max(0, min(len(ordered) - 1, round(0.95 * (len(ordered) - 1))))
        return ordered[idx]


class KbStore(Protocol):
    def reuse_counts(self) -> Sequence[int]:
        """Reuse count for every KB entry currently in the store."""


# --------------------------------------------------------------------------
# Widget
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class WidgetState:
    added_today: int
    pruned_today: int
    hit_rate: float
    median_reuse: float
    p95_trend_ms: float
    sparkline: Sequence[float]
    red_flags: Sequence[str]


class LearningLoopHealthWidget:
    def __init__(self, kb: KbStore) -> None:
        self._kb = kb

    # -- computation -------------------------------------------------------

    def compute(self, history: Sequence[DayStats]) -> WidgetState:
        window = list(history)[-SPARKLINE_BUCKETS:]
        today = window[-1] if window else None

        added_today = today.kb_added if today else 0
        pruned_today = today.kb_pruned if today else 0
        hit_rate = today.hit_rate if today else 0.0

        reuse = list(self._kb.reuse_counts())
        median_reuse = statistics.median(reuse) if reuse else 0.0

        baseline = [d.p95_duration_ms for d in window[:-1] if d.p95_duration_ms]
        p95_today = today.p95_duration_ms if today else 0.0
        p95_trend = p95_today - (statistics.median(baseline) if baseline else p95_today)

        return WidgetState(
            added_today=added_today,
            pruned_today=pruned_today,
            hit_rate=hit_rate,
            median_reuse=median_reuse,
            p95_trend_ms=p95_trend,
            sparkline=[d.hit_rate for d in window],
            red_flags=self._red_flags(window),
        )

    def _red_flags(self, window: Sequence[DayStats]) -> list[str]:
        flags: list[str] = []

        if self._low_hit_streak(window) >= CONSECUTIVE_LOW_HIT_DAYS:
            flags.append(
                f"hit rate < {HIT_RATE_FLOOR:.0%} for "
                f"{self._low_hit_streak(window)} consecutive days"
            )

        if self._grew_with_zero_retrievals(window):
            flags.append(
                f"KB grew {STAGNANT_GROWTH_DAYS} days with zero retrievals"
            )

        return flags

    @staticmethod
    def _low_hit_streak(window: Sequence[DayStats]) -> int:
        streak = 0
        for day in reversed(window):
            if day.hit_rate < HIT_RATE_FLOOR:
                streak += 1
            else:
                break
        return streak

    @staticmethod
    def _grew_with_zero_retrievals(window: Sequence[DayStats]) -> bool:
        if len(window) < STAGNANT_GROWTH_DAYS:
            return False
        tail = window[-STAGNANT_GROWTH_DAYS:]
        return (
            all(d.net_kb_growth > 0 for d in tail)
            and all(d.kb_retrievals == 0 for d in tail)
        )

    # -- rendering ---------------------------------------------------------

    def render(self, state: WidgetState) -> str:
        flag = " !! " if state.red_flags else ""
        lines = [
            f"{flag}LEARNING LOOP HEALTH{flag}",
            f"KB today      +{state.added_today} / -{state.pruned_today}",
            f"Hit rate      {state.hit_rate:6.1%}  {sparkline(state.sparkline)}",
            f"Median reuse  {state.median_reuse:6.1f} per entry",
            f"p95 trend     {state.p95_trend_ms:+9.0f} ms",
        ]
        lines += [f"  RED: {f}" for f in state.red_flags]
        return "\n".join(lines)


SPARK_GLYPHS = "_.-~+*#"


def sparkline(values: Iterable[float]) -> str:
    vals = list(values)
    if not vals:
        return ""
    lo, hi = min(vals), max(vals)
    span = hi - lo
    glyphs = []
    for v in vals:
        step = 0 if span == 0 else round((v - lo) / span * (len(SPARK_GLYPHS) - 1))
        glyphs.append(SPARK_GLYPHS[step])
    return "".join(glyphs)


def empty_week(today: date) -> list[DayStats]:
    return [
        DayStats(day=today - timedelta(days=i), tasks_total=0, tasks_with_prior_runs=0,
                 kb_added=0, kb_pruned=0, kb_retrievals=0)
        for i in range(SPARKLINE_BUCKETS - 1, -1, -1)
    ]