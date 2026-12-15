"""Per-task metrics collection, latency percentiles, cost accounting and reporting.

Replaces the legacy binary success counter with a :class:`MetricsCollector` that
records, for every task: ``duration_ms``, ``token_in``, ``token_out``,
``retry_count``, ``tool_calls_made`` and ``cache_hit``.

Public surface
--------------
* ``MetricsCollector``  - thread-safe accumulator / query API.
* ``collector``         - process-wide singleton used by the runtime.
* ``dashboard_widget``  - single dict for the UI widget.
* ``python -m cli.metrics --report daily`` - prints a table and appends a JSON
  line to ``metrics/history.jsonl`` for trend charts.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

__all__ = [
    "TaskRecord",
    "MetricsCollector",
    "collector",
    "reset_collector",
    "dashboard_widget",
    "daily_report",
    "render_table",
    "append_history",
    "main",
]

# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #

HISTORY_PATH = Path(os.environ.get("METRICS_HISTORY_PATH", "metrics/history.jsonl"))

#: USD per 1k tokens / per tool call / per retry.  Override via env or pricing().
DEFAULT_PRICING: Dict[str, float] = {
    "input_per_1k": 0.003,
    "output_per_1k": 0.015,
    "tool_call": 0.0004,
    "retry": 0.0002,
}

LATENCY_QUANTILES = (50, 95, 99)


def pricing() -> Dict[str, float]:
    """Return the active price book, honouring ``METRICS_PRICING`` overrides."""
    book = dict(DEFAULT_PRICING)
    raw = os.environ.get("METRICS_PRICING")
    if raw:
        try:
            book.update({k: float(v) for k, v in json.loads(raw).items()})
        except (ValueError, TypeError):
            pass
    return book


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# records
# --------------------------------------------------------------------------- #


@dataclass
class TaskRecord:
    """One completed task, exactly the fields the collector is required to keep."""

    task_id: str
    duration_ms: float
    token_in: int = 0
    token_out: int = 0
    retry_count: int = 0
    tool_calls_made: int = 0
    cache_hit: bool = False
    success: bool = True
    kb_hit: bool = False
    cost_usd: float = 0.0
    tags: Dict[str, str] = field(default_factory=dict)
    recorded_at: str = field(default_factory=utcnow)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _cost(record: TaskRecord, book: Mapping[str, float]) -> float:
    return (
        record.token_in / 1000.0 * book["input_per_1k"]
        + record.token_out / 1000.0 * book["output_per_1k"]
        + record.tool_calls_made * book["tool_call"]
        + record.retry_count * book["retry"]
    )


# --------------------------------------------------------------------------- #
# statistics helpers
# --------------------------------------------------------------------------- #


def percentile(values: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile; ``q`` in [0, 100].  Returns 0.0 if empty."""
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1