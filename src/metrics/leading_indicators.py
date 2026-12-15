"""Leading-indicator metrics for agent/automation tasks.

Pass/fail rate is a lagging indicator: by the time a task fails outright, the
degradation has usually been visible for days in slower responses, silent
retries, fallback paths and rising cost.  ``LeadingIndicatorCollector`` records
per-task signals that are *independent* of pass/fail:

* wall-clock duration (p50 / p95)
* tool-call count
* retry count
* fallback-path usage
* token / cost consumed
* output length

They are exposed through:

* ``metrics report --window 7d`` CLI command
* a three-panel dashboard widget (``render_dashboard`` / ``dashboard_panels``)

Alerts fire when p95 duration or cost per successful task rises more than 25%
over the prior, equally sized window.

The same signals back a leading-indicator dashboard widget
(``metrics dashboard``) which tracks the things that degrade *before* failures
do:

* p50 / p95 task duration vs. a 7-day rolling baseline
* retry rate per ``task_class``
* tool-level error rate
* token / cost per successful task
* verification pass rate
* knowledge-citation rate
* a "near-miss" list of tasks that succeeded but exceeded 2x the median
  duration for their class, or required >= 1 retry

Snapshots are persisted to ``metrics/history.parquet`` (with a JSONL fallback
when pandas/pyarrow are unavailable) and a daily digest is emitted listing the
top 3 anomalies ranked by deviation from the rolling baseline.

Leading-indicator telemetry
---------------------------

``LeadingIndicatorCollector`` is the thin, append-only recorder that backs the
``status --leading`` widget.  For every task it stores:

* ``latency_ms`` -- wall-clock duration of the task
* ``token_cost`` -- tokens (or currency) consumed by the task
* ``tool_call_count`` -- number of tool invocations issued
* ``silent_retries`` -- intra-task tool errors that were retried internally and
  still ended with the task reported as a success

Records are appended to ``metrics/telemetry.jsonl`` and aggregated over a
7-day rolling window into p50 / p95 latency, cost per task, average tool calls
per task and a silent-retry rate percentage.  Two thresholds raise an
``Alert``:

* p95 latency rises more than 40% over the trailing 7-day mean latency
* silent retry rate exceeds 5%
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

__all__ = [
    "TaskMetrics",
    "TaskMetricsStore",
    "JsonlTaskMetricsStore",
    "InMemoryTaskMetricsStore",
    "LeadingIndicatorCollector",
    "TaskTypeMetrics",
    "MetricsReport",
    "Alert",
    "TelemetryRecord",
    "LeadingIndicatorDashboard",
    "TELEMETRY_PATH",
    "P95_LATENCY_ALERT_RATIO",
    "SILENT_RETRY_ALERT_RATE",
    "LEADING_WINDOW_DAYS",
]

TELEMETRY_PATH = Path("metrics") / "telemetry.jsonl"
LEADING_WINDOW_DAYS = 7
P95_LATENCY_ALERT_RATIO = 1.40
SILENT_RETRY_ALERT_RATE = 0.05


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile; returns 0.0 for an empty sample."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * max(0.0, min(1.0, pct))
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return float(ordered[int(pos)])
    frac = pos - low
    return float(ordered[low] * (1 - frac) + ordered[high] * frac)


@dataclass
class TelemetryRecord:
    """A single per-task leading-indicator observation."""

    task_id: str
    ts: str
    latency_ms: float
    token_cost: float
    tool_call_count: int
    silent_retries: int = 0
    success: bool = True
    task_class: str = "default"

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "TelemetryRecord":
        return cls(
            task_id=str(raw.get("task_id", uuid.uuid4().hex)),
            ts=str(raw.get("ts", _utcnow().isoformat())),
            latency_ms=float(raw.get("latency_ms", 0.0)),
            token_cost=float(raw.get("token_cost", 0.0)),
            tool_call_count=int(raw.get("tool_call_count", 0)),
            silent_retries=int(raw.get("silent_retries", 0)),
            success=bool(raw.get("success", True)),
            task_class=str(raw.get("task_class", "default")),
        )

    @property
    def when(self) -> datetime:
        with contextlib.suppress(ValueError):
            return datetime.fromisoformat(self.ts)
        return _utcnow()


@dataclass
class Alert:
    name: str
    detail: str
    severity: str = "warning"


@dataclass
class LeadingIndicatorDashboard:
    """Aggregated 7-day rolling view of the leading indicators."""

    window_days: int
    samples: int
    p50_latency_ms: float
    p95_latency_ms: float
    mean_latency_ms: float
    cost_per_task: float
    avg_tool_calls_per_task: float
    silent_retry_rate_pct: float
    alerts: List[Alert] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "window_days": self.window_days,
            "samples": self.samples,
            "p50_latency_ms": round(self.p50_latency_ms, 2),
            "p95_latency_ms": round(self.p95_latency_ms, 2),