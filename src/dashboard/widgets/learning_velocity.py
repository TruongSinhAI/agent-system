"""Learning velocity widget for the ops dashboard.

Panels
------
1. KB growth sparkline ....... entries added / deduplicated / pruned per day
2. Retrieval hit rate ........ trailing 7- and 30-day hit rate with the
                               ``kb_delta_ms`` latency impact overlaid
3. Quality histogram ......... graded rubric score distribution with a
                               rolling 30-day mean trend line
4. Knowledge gaps ............ top-10 most-reused entries and top-5 task types
                               with zero retrieval coverage
5. Learning velocity ......... 30-day sparkline of traces recorded, rules
                               generated and rules cited in real task runs,
                               plus the KB coverage line

Learning velocity widget (four panels)
--------------------------------------
``learning_velocity`` is registered in the dashboard registry and renders:

1. ``kb_entries_added``  30-day sparkline of knowledge entries added per day
2. ``kb_hit_rate``       gauge of ``retrieval_hits / total_tasks``
3. ``task_signatures``   top 10 recurring task signatures with count and
                         median duration
4. ``cold_start``        banner shown while ``total_entries < 25``

Cite tracking
-------------
The executor logs, for every task execution, the ``rule_ids`` it injected into
the prompt. Series (c) of the sparkline is therefore the set of rules that were
actually cited, which makes generated-but-never-cited rules visible as a gap
between series (b) and series (c).

Scriptable / alertable surface
------------------------------
    ops-dashboard --widget learning_velocity --json
    ops-dashboard --widget learning_velocity --register-alerts
    ops-dashboard cli kb status

Threshold alert registered by this widget:

    kb_hit_rate < 0.20   (armed only once the trailing window holds >= 1000 tasks)
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable, Iterable, Mapping, Sequence

# --------------------------------------------------------------------------- #
# thresholds
# --------------------------------------------------------------------------- #

KB_HIT_RATE_MIN = 0.20
KB_HIT_RATE_MIN_TASKS = 1000
ALERT_RULE_ID = "kb_hit_rate_low"
ALERT_METRIC = "kb_hit_rate"
ALERT_OPERATOR = "<"
ALERT_VALUE = KB_HIT_RATE_MIN
ALERT_SEVERITY = "warning"
ALERT_OWNER = "ops-knowledge"

TRAILING_WINDOWS = (7, 30)
QUALITY_BINS = 10
ROLLING_MEAN_WINDOW = 30
TOP_REUSED = 10
TOP_GAPS = 5

SPARK_RAMP = "\u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"

# --------------------------------------------------------------------------- #
# learning velocity widget
# --------------------------------------------------------------------------- #

WIDGET_ID = "learning_velocity"
WIDGET_TITLE = "Learning velocity"

VELOCITY_DAYS = 30
TOP_SIGNATURES = 10
COLD_START_ENTRIES = 25
GAUGE_WIDTH = 20

PANEL_ENTRIES_ADDED = "kb_entries_added"
PANEL_HIT_RATE = "kb_hit_rate"
PANEL_SIGNATURES = "task_signatures"
PANEL_COLD_START = "cold_start"

PANEL_ORDER = (
    PANEL_ENTRIES_ADDED,
    PANEL_HIT_RATE,
    PANEL_SIGNATURES,
    PANEL_COLD_START,
)


@dataclass(frozen=True)
class TaskSignature:
    """A recurring task signature with its observed count and duration."""

    signature: str
    count: int
    median_duration_s: float

    def as_row(self) -> dict[str, Any]:
        return {
            "signature": self.signature,
            "count": self.count,
            "median_duration_s": self.median_duration_s,
        }


@dataclass(frozen=True)
class Panel:
    """A single rendered panel of the widget."""

    key: str
    title: str
    kind: str
    value: Any
    text: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "kind": self.kind,
            "value": self.value,
            "text": self.text,
        }


@dataclass
class LearningVelocityWidget:
    """Four-panel learning velocity widget."""

    entries_added_per_day: Sequence[int] = field(default_factory=list)
    retrieval_hits: int = 0
    total_tasks: int = 0
    signatures: Sequence[TaskSignature] = field(default_factory=list)
    total_entries: int = 0

    # -- derived values -------------------------------------------------- #

    @property
    def hit_rate(self) -> float:
        if not self.total_tasks:
            return 0.0
        return self.retrieval_hits / self.total_tasks

    @property
    def entries_added_total(self) -> int:
        return sum(self.entries_added_per_day)

    @property
    def cold_start(self) -> bool:
        return self.total_entries < COLD_START_ENTRIES

    # -- panels ---------------------------------------------------------- #