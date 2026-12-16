"""Learning Loop dashboard widget.

Renders four panels for the self-improving knowledge loop:

  1. KB growth sparkline over the last 30 days (net entries added per day)
  2. Retrieval hit rate — percentage of tasks where a KB entry was
     retrieved AND actually used
  3. Top-10 recurring task patterns, with occurrence counts
  4. A prominent 'Cold Start' banner whenever the KB holds fewer than 20
     entries

Every number comes from a single aggregator, ``get_learning_metrics()``,
which reads the KB store and the task trace log (``src/knowledge/metrics.py``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable, Iterable, Sequence

from src.knowledge.metrics import LearningMetrics, get_learning_metrics

GROWTH_WINDOW_DAYS = 30
TOP_PATTERN_COUNT = 10
COLD_START_KB_FLOOR = 20


# --------------------------------------------------------------------------
# Widget
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class WidgetState:
    kb_growth: Sequence[int]
    hit_rate: float
    top_patterns: Sequence[tuple[str, int]]
    kb_entries: int
    cold_start: bool


class LearningLoopWidget:
    def __init__(
        self, metrics: Callable[[], LearningMetrics] = get_learning_metrics
    ) -> None:
        self._metrics = metrics

    # -- computation -------------------------------------------------------

    def compute(self) -> WidgetState:
        metrics = self._metrics()
        growth = list(metrics.kb_growth)[-GROWTH_WINDOW_DAYS:]
        patterns = list(metrics.top_patterns)[:TOP_PATTERN_COUNT]
        return WidgetState(
            kb_growth=growth,
            hit_rate=metrics.hit_rate,
            top_patterns=patterns,
            kb_entries=metrics.kb_entries,
            cold_start=metrics.kb_entries < COLD_START_KB_FLOOR,
        )

    # -- rendering ---------------------------------------------------------

    def render(self, state: WidgetState) -> str:
        lines = ["LEARNING LOOP"]
        lines.append(
            f"KB growth {GROWTH_WINDOW_DAYS}d  {sparkline(state.kb_growth)}"
        )
        lines.append(f"Hit rate        {state.hit_rate:6.1%}")
        lines.append(f"Top {TOP_PATTERN_COUNT} patterns")
        if state.top_patterns:
            width = max(len(name) for name, _ in state.top_patterns)
            for rank, (name, count) in enumerate(state.top_patterns, start=1):
                lines.append(f"  {rank:>2}. {count:>4}x  {name:<{width}}")
        else:
            lines.append("       (none recorded)")
        if state.cold_start:
            lines.append(
                f"!! COLD START — {state.kb_entries} KB entries "
                f"(< {COLD_START_KB_FLOOR}) !!"
            )
        return "\n".join(lines)


SPARK_GLYPHS = "_.-~+*#"


def sparkline(values: Iterable[int]) -> str:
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


def empty_metrics(today: date) -> LearningMetrics:
    return LearningMetrics(
        kb_growth=[0] * GROWTH_WINDOW_DAYS,
        hit_rate=0.0,
        top_patterns=[],
        kb_entries=0,
        as_of=today,
    )