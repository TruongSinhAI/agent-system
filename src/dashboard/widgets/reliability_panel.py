"""Reliability panel for the dashboard.

Success rate alone cannot detect degradation.  A system can hold a 99%
success rate while tasks quietly get easier, durations drift upward,
retries multiply behind the "successful" label, and the knowledge base
stops actually influencing execution.  This module adds a panel that
surfaces those four blind spots.

Wired into the CLI as:

    <cli> status --panel reliability
"""

from __future__ import annotations

import argparse
import math
import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, List, Optional, Protocol, Sequence, Tuple

PANEL_NAME = "reliability"
DEFAULT_WINDOW_DAYS = 30
DEFAULT_SIGMA = 3.0


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskRecord:
    """One completed task as recorded by the execution store."""

    task_id: str
    started_at: datetime
    duration_s: float
    steps: int
    tools: int
    succeeded: bool
    retries: int = 0
    retrieval_count: int = 0
    retrieval_hits: int = 0


@dataclass(frozen=True)
class KbEntry:
    """One knowledge base entry, with the day it was added."""

    entry_id: str
    added_at: datetime


class ReliabilitySource(Protocol):
    """Everything the panel needs, pulled from the existing stores."""

    def tasks_since(self, since: datetime) -> Iterable[TaskRecord]:
        ...

    def kb_entries_since(self, since: datetime) -> Iterable[KbEntry]:
        ...

    def kb_total_entries(self) -> int:
        ...


# --------------------------------------------------------------------------
# Small stats helpers (stdlib only, no numpy dependency)
# --------------------------------------------------------------------------


def percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo ==