from __future__ import annotations

"""Task outcome tracking, metrics aggregation and dashboard reporting.

Replaces the previous binary success boolean with a four-state outcome enum
and records per-task duration_ms, token_in/token_out, tool_call_count,
retry_count and cost.  Every task is appended to a daily metrics log at
``metrics/daily.jsonl`` which is then aggregated into

    (success_rate, (p50_duration_ms, p95_duration_ms), retry_rate, degraded_rate)

instead of the old single 'Success rate: 100.0%' float.

The ``dashboard`` CLI command renders that data twice: a fixed-width terminal
table and a self-contained HTML widget with four panels:

    1. tasks/day trend
    2. p50/p95 latency by task_type
    3. token cost per task_type
    4. knowledge base growth curve
"""

import argparse
import json
import os
import sys
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timezone
from enum import Enum
from html import escape
from pathlib import Path
from typing import Iterable, Sequence

METRICS_DIR = Path("metrics")
DAILY_JSONL = METRICS_DIR / "daily.jsonl"
DASHBOARD_HTML = METRICS_DIR / "dashboard.html"


class Outcome(Enum):
    """Four-state task outcome."""

    SUCCESS = "success"
    SUCCESS_WITH_RETRY = "success_with_retry"
    SUCCESS_DEGRADED = "success_degraded"  # fallback path, timeout retry or partial output
    FAILURE = "failure"

    @property
    def succeeded(self) -> bool:
        return self is not Outcome.FAILURE

    @property
    def degraded(self) -> bool:
        return self is Outcome.SUCCESS_DEGRADED


@dataclass
class TaskResult:
    """Per-task record: outcome plus duration/retry/tool-call counters."""

    task_id: str
    outcome: Outcome
    duration_ms: float
    retry_count: int = 0
    tool_call_count: int = 0
    detail: str = ""
    task_type: str = "generic"
    token_in: int = 0
    token_out: int = 0
    cost: float = 0.0
    kb_entries_added: int = 0

    @property
    def succeeded(self) -> bool:
        return self.outcome.succeeded

    @property
    def degraded(self) -> bool:
        return self.outcome.degraded

    @property
    def tokens(self) -> int:
        return self.token_in + self.token_out


@dataclass
class RunReport:
    """Aggregate metric: (success_rate, (p50, p95), retry_rate, degraded_rate)."""

    results: Sequence[TaskResult] = field(default_factory=list)

    def metric(self) -> tuple[float, tuple[float, float], float, float]:
        n = len(self.results)
        if n == 0:
            return (0.0, (0.0, 0.0), 0.0, 0.0)

        successes = sum(1 for r in self.results if r.succeeded)
        retries = sum(1 for r in self.results if r.retry_count > 0)
        degraded = sum(1 for r in self.results if r.degraded)

        durations = sorted(r.duration_ms for r in self.results)
        return (
            successes / n,
            (_percentile(durations, 50), _percentile(durations, 95)),
            retries / n,
            degraded / n,
        )

    def format_metric(self) -> str:
        success_rate, (p50, p95), retry_rate, degraded_rate = self.metric()
        return (
            f"success_rate={success_rate:.3f} "
            f"duration_p50_ms={p50:.1f} duration_p95_ms={p95:.1f} "
            f"retry_rate={retry_rate:.3f} degraded_rate={degraded_rate:.3f}"
        )


def _percentile(sorted_values: Sequence[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    k = (len(sorted_values) - 1) * (pct / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = k - lo
    return float(sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac)


def report(results: Iterable[TaskResult]) -> str:
    """Human-readable replacement for 'Success rate: 100.0%'."""
    return RunReport(list(results)).format_metric()


# --------------------------------------------------------------------------
# Metrics layer: per-task records aggregated into metrics/daily.jsonl
# --------------------------------------------------------------------------


@dataclass
class MetricsRecord:
    """One line of metrics/daily.jsonl."""

    day: str
    task_id: str
    task_type: str
    outcome: str
    duration_ms: float
    token_in: int
    token_out: int
    tool_call_count: int
    retry_count: int
    cost: float
    kb_entries_added: int = 0

   