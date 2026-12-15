"""Learning Loop dashboard widget.

Renders four 30-day time series that together describe whether the agent
system is actually improving:

  1. Task volume
  2. Declared success rate vs. near-miss-adjusted success rate (overlay)
  3. KB entry count + retrieval hit rate (% of tasks with a match >= 0.80)
  4. Mean duration: cold-start vs. KB-warm tasks

Footer: seconds saved today, computed as
    warm_savings = warm_tasks * (cold_mean_ms - warm_mean_ms)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Iterable, List, Optional, Sequence

WINDOW_DAYS = 30
KB_HIT_THRESHOLD = 0.80
MS_PER_SECOND = 1000.0


# --------------------------------------------------------------------------- #
# Raw daily input
# --------------------------------------------------------------------------- #
@dataclass
class DailyLearningStats:
    """One day of raw counters. All counters are non-negative integers."""

    day: date
    tasks: int = 0
    declared_successes: int = 0
    near_misses: int = 0          # tasks that "succeeded" but hit a near-miss
    kb_entries: int = 0           # KB entries added that day
    kb_queries: int = 0
    kb_hits: int = 0              # tasks whose best match scored >= KB_HIT_THRESHOLD
    cold_tasks: int = 0           # tasks run without a usable KB match
    cold_total_ms: int = 0
    warm_tasks: int = 0           # tasks run with a KB match
    warm_total_ms: int = 0

    def __post_init__(self) -> None:
        for name, value in (
            ("tasks", self.tasks),
            ("declared_successes", self.declared_successes),
            ("near_misses", self.near_misses),
            ("kb_entries", self.kb_entries),
            ("kb_queries", self.kb_queries),
            ("kb_hits", self.kb_hits),
            ("cold_tasks", self.cold_tasks),
            ("cold_total_ms", self.cold_total_ms),
            ("warm_tasks", self