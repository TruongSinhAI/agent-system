"""metrics.py — task metrics record, derived metrics, rolling-window store, CLI.

Extends the previous binary success flag into a full per-task metrics record:

    task_type, duration_ms, tokens_in, tokens_out, retry_count,
    p50_latency_ms, p95_latency_ms, cost_usd, tool_call_count,
    kb_entries_retrieved, kb_entries_cited, verified

plus the derived metric:

    kb_hit_rate = tasks where a retrieved entry was actually cited in the
                  final output / tasks that retrieved something

Events are appended to `metrics/events.jsonl`. Window views (7d, 30d, …) are
computed from the raw event stream at query time; there are no daily counters
to overwrite, so a 30-day view still contains every event of the last 30 days.

Aggregation helpers exposed by the store:

    percentile(metric, p)   — p-th percentile of one metric over a window
    by_type(field)          — per-task_type breakdown of a metric
    trend(days)             — daily series for a metric over N days
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import statistics
import sys
import time
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator, Mapping, Sequence

log = logging.getLogger(__name__)

SCHEMA_VERSION = 3  # v2 added kb fields; v3 adds task_type/tokens_*/verified

DEFAULT_EVENTS_PATH = "metrics/events.jsonl"

# --------------------------------------------------------------------------
# Per-task metrics record
# --------------------------------------------------------------------------


@dataclass
class TaskMetrics:
    """One record per completed task. Replaces the old `success: bool`."""

    task_id: str
    ts: float  # unix epoch, UTC
    success: bool

    task_type: str = "default"
    verified: bool = True

    duration_ms: int = 0
    p50_latency_ms: int = 0
    p95_latency_ms: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    retry_count: int = 0
    tool_call_count: int = 0
    kb_entries_retrieved: int = 0

    # Set by the retrieval/citation pass; drives kb_hit_rate.
    kb_entries_cited: int = 0

    # Backwards compatibility with v2 records on disk.
    token_in: int = 0
    token_out: int = 0

    def __post_init__(self) -> None:
        if self.kb_entries_cited > self.kb_entries_retrieved:
            # A citation cannot outlive the retrieval that produced it.
            self.kb_entries_cited = self.kb_entries_retrieved
        if self.tokens_in == 0 and self.token_in:
            self.tokens_in = self.token_in
        if self.tokens_out == 0 and self.token_out:
            self.tokens_out = self.token_out

    @property
    def retrieved_anything(self) -> bool:
        return self.kb_entries_retrieved > 0

    @property
    def kb_hit(self) -> bool:
        """True when a retrieved entry was actually cited in the final output."""
        return self.retrieved_anything and self.kb_entries_cited > 0

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_json(cls, line: str) -> "TaskMetrics":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in json.loads(line).items() if k in known})


# --------------------------------------------------------------------------
# Derived metrics
# --------------------------------------------------------------------------


@dataclass
class WindowMetrics:
    window: str
    tasks: int
    success_rate: float
    throughput_per_hour: float
    duration_ms_p50: float
    duration_ms_p95: float
    latency_p50_ms: float
    latency_p95_ms: float
    tokens_in: int
    tokens_out: int
    cost_usd: float
    retry_count: int
    tool_call_count: int
    kb_entries_retrieved: int
    kb_retrieving_tasks: int
    kb_hit_rate: float | None  # None when no task retrieved anything
    failures: int = 0
    unverified: int = 0


def _pct(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
   