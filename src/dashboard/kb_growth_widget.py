"""Ops dashboard: knowledge-base growth widget and `kb` CLI.

Adds `KBGrowthWidget`, which renders three panels:

  (a) KB entry count sparkline over the trailing 30 days,
  (b) top-10 most-reused task recipes by `reuse_count`,
  (c) a "coverage gap" list of task_types with more than 20 daily
      occurrences and zero KB entries.

Adds `KnowledgeCompoundWidget`, rendered by `dashboard --widget kb`, which
renders four panels:

  (a) KB entry count with a 30-day zero-based sparkline,
  (b) playbook hit rate -- % of today's tasks that matched an existing
      playbook,
  (c) median tokens/latency for playbook-matched vs cold-start tasks,
      side by side,
  (d) top 5 signatures by volume with their promotion status.

The same four panels are exportable as CSV with `dashboard --widget kb
--csv`. The coverage-gap list is exposed as CSV by the CLI command
`kb gaps --min-occurrences 20`.
"""

from __future__ import annotations

import argparse
import csv
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from statistics import median
from typing import Iterable, List, Optional, Protocol, Sequence, Tuple

SPARKLINE_BLOCKS = " .:-=+*#%@"
SPARKLINE_DAYS = 30
TOP_RECIPE_LIMIT = 10
TOP_SIGNATURE_LIMIT = 5
DEFAULT_MIN_OCCURRENCES = 20
WIDGET_KB = "kb"
WIDGETS = (WIDGET_KB,)


# --------------------------------------------------------------------------
# Data access
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class PlaybookMetrics:
    """Playbook match/cost metrics for a window of tasks."""

    tasks: int
    matched: int
    matched_median_tokens: float
    matched_median_latency_ms: float
    cold_median_tokens: float
    cold_median_latency_ms: float

    @property
    def hit_rate(self) -> float:
        if not self.tasks:
            return 0.0
        return self.matched / self.tasks


@dataclass(frozen=True)
class SignatureVolume:
    """A signature ranked by task volume, with its promotion status."""

    signature: str
    volume: int
    promoted: bool


class KBStore(Protocol):
    """Minimal store surface the widget and CLI depend