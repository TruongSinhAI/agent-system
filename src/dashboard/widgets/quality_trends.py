```python
"""Terminal dashboard widgets backed by the agent task log.

Three widgets are provided:

* :class:`QualityTrendWidget` -- 7/30-day sparklines for first-pass success
  rate, eventual success rate and near-miss count, drawn with ASCII bars so
  they render correctly in any terminal.
* :class:`RetryHeatmapWidget` -- task-category x retry-count matrix that
  highlights the categories with the highest self-correction rates.
* :class:`KnowledgeROIWidget` -- per-day fraction of tasks that had a
  retrieved knowledge-base entry injected, plus the delta in first-pass
  success rate between tasks with and without retrieved context.

All widgets accept a plain ``Iterable[TaskEvent]`` (see :func:`load_task_log`
for building those from a JSON-lines task log) and render to plain text via
``render()``.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

__all__ = [
    "TaskEvent",
    "load_task_log",
    "QualityTrendWidget",
    "RetryHeatmapWidget",
    "KnowledgeROIWidget",
    "Dashboard",
    "main",
]

#: ASCII ramp used for sparkline bars (low -> high density).
_ASCII_RAMP = " .:-=+*#%@"
_GAP_CHAR = "-"
_NO_DATA = "n/a"


# --------------------------------------------------------------------------- #
# Task log model
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class TaskEvent:
    """One completed task as recorded in the task log."""

    task_id: str
    ts: datetime
    category: str
    first_pass_success: bool
    eventual_success: bool
    near_miss: bool
    retries: int
    kb_injected: bool
    kb_entry_id: Optional[str] = None

    @property
    def self_corrected(self) -> bool:
        """A task counts as self-corrected when it needed at least one retry."""
        return self.retries > 0

    @property
    def day(self)