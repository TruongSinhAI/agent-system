"""Terminal dashboard widgets backed by the agent task log.

Four widgets are provided:

* :class:`QualityTrendWidget` -- 7/30-day sparklines for first-pass success
  rate, eventual success rate and near-miss count, drawn with ASCII bars so
  they render correctly in any terminal.
* :class:`RetryHeatmapWidget` -- task-category x retry-count matrix that
  highlights the categories with the highest self-correction rates.
* :class:`KnowledgeROIWidget` -- per-day fraction of tasks that had a
  retrieved knowledge-base entry injected, plus the delta in first-pass
  success rate between tasks with and without retrieved context.
* :class:`TraceDashboardWidget` -- four-panel trace-log dashboard:
  (1) tasks/hour sparkline over the last 24h, (2) p50/p95 duration per task
  type, (3) success-rate trend over 14 days, and (4) knowledge-base growth
  together with the playbook reuse rate.

All widgets accept a plain ``Iterable[TaskEvent]`` (see :func:`load_task_log`
for building those from a JSON-lines task log) and render to plain text via
``render()``.  :class:`TraceDashboardWidget` additionally exposes the exact
numbers it draws through :meth:`~TraceDashboardWidget.to_json`, which is what
``system report --json`` emits for external monitoring.

Widgets are registered in :data:`WIDGET_REGISTRY` under a stable id and each
carries a refresh interval in :data:`WIDGET_REFRESH_SECONDS`; the
``quality_trends`` panel refreshes every 60 seconds.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "TaskEvent",
    "load_task_log",
    "Widget",
    "QualityTrendWidget",
    "RetryHeatmapWidget",
    "KnowledgeROIWidget",
    "TraceDashboardWidget",
    "WIDGET_REGISTRY",
    "WIDGET_REFRESH_SECONDS",
    "Dashboard",
    "build_report",
    "main",
]

#: ASCII ramp used for sparkline bars (low -> high density).
_ASCII_RAMP = " .:-=+*#%@"
_GAP_CHAR = "-"
_NO_DATA = "n/a"

#: Width (in columns) of every sparkline drawn by the dashboard.
_SPARK_WIDTH = 48

#: Number of hourly buckets rendered by the tasks/hour panel.
_HOURS_WINDOW = 24

#: Number of daily buckets rendered by the success-rate trend panel.
_TREND_DAYS = 14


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
    task_type: Optional[str] = None
    duration_s: Optional[float] = None
    playbook_id: Optional[str] = None
    kb_first_seen: Optional[datetime] = None

    @property
    def self_corrected(self) -> bool:
        """A task counts as self-corrected when it needed at least one retry."""
        return self.retries > 0

    @property
    def day(self) -> date:
        """Calendar day (UTC) the task completed on."""
        return _as_utc(self.ts).date()

    @property
    def hour(self) -> datetime:
        """The hour bucket (UTC, minute/second zeroed) the task falls into."""
        utc = _as_utc(self.ts)
        return utc.replace(minute=0, second=0, microsecond=0)

    @property
    def kind(self) -> str:
        """Task type used for latency grouping, falling back to category."""
        return self.task_type or self.category or "unknown"


def _as_utc(value: datetime) -> datetime:
    """Normalise a timestamp to naive-UTC for bucketing arithmetic."""
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def load_task_log(path: str) -> List