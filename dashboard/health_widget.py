Terminal health dashboard for the task-automation CLI.

Adds a ``dashboard`` subcommand that renders a four-widget health panel:

1. **Throughput** -- sparkline of tasks/day over the trailing window (14 days
   by default) plus totals, averages and week-over-week delta.
2. **Quality** -- score trend sparkline measured against the configured
   baseline, with delta and warn/fail thresholds.
3. **Task types** -- top 5 task types by volume with p50/p95 latency and a
   week-over-week trend arrow.
4. **Knowledge base** -- entry growth (sparkline + weekly delta) and the
   retrieval hit-rate gauge.

It also adds a **daily digest** widget: a compact Markdown report written to
``reports/daily_digest.md`` and echoed by ``status --digest``. The digest
covers tasks today, verified-success rate, soft-failure rate, latency p50/p95
per top-5 task type, token cost (total and per-task median), retry rate,
knowledge base size and its delta vs. yesterday, and a 7-day sparkline of the
soft-failure rate. Any metric that moved more than ``DIGEST_REGRESSION_PCT``
(20%) day-over-day is tagged with a ``REGRESSION`` marker.

Two operational modes are supported:

``dashboard --watch 60``
    Refresh in place every 60 seconds using :class:`rich.live.Live` (falls back
    to a full-screen clear when ``rich`` is unavailable).

``dashboard --json``
    Emit a stable, machine-readable payload on stdout for piping into
    monitoring systems (Prometheus text scrapers, ``jq``, log shippers).
    Combined with ``--watch`` it emits one JSON object per line (JSON Lines).

The command is intentionally free of hard dependencies on the data layer: pass
any object implementing :class:`StatsProvider` (see :meth:`StatsProvider.snapshot`)
or let the built-in deterministic sample provider be used for demos/tests.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

SCHEMA_VERSION = "1.0"
COMMAND_NAME = "dashboard"
DEFAULT_WINDOW_DAYS = 14
DEFAULT_TOP_N = 5
DEFAULT_WATCH_SECONDS = 60
SPARKLINE_RAMP = "▁▂▃▄▅▆▇█"

QUALITY_WARN_DELTA = -2.0
QUALITY_FAIL_DELTA = -5.0
HIT_RATE_WARN = 0.75
HIT_RATE_FAIL = 0.60

try:  # pragma: no cover - optional dependency
    from rich import box
    from rich

# ---------------------------------------------------------------------------
# Daily digest
# ---------------------------------------------------------------------------

DIGEST_SCHEMA_VERSION = "1.0"
DIGEST_PATH = os.path.join("reports", "daily_digest.md")
DIGEST_TOP_N = 5
DIGEST_SPARKLINE_DAYS = 7
DIGEST_REGRESSION_PCT = 20.0
DIGEST_REGRESSION_MARKER = "REGRESSION"


def sparkline(values: Sequence[float]) -> str:
    """Map a sequence of numbers onto the :data:`SPARKLINE_RAMP` glyph ramp."""
    if not values:
        return ""
    lo = min(values)
    hi = max(values)
    span = hi - lo
    if span <= 0:
        return SPARKLINE_RAMP[len(SPARKLINE_RAMP) // 2] * len(values)
    out = []
    for value in values:
        idx = int((value - lo) / span * (len(SPARKLINE_RAMP) - 1))
        idx = max(0, min(len(SPARKLINE_RAMP) - 1, idx))
        out.append(SPARKLINE_RAMP[idx])
    return "".join(out)


def pct_change(current: float, previous: float) -> float:
    """Day-over-day percentage change; ``0.0`` when the baseline is empty."""
    if not previous:
        return 0.0
    return (current - previous) / abs(previous) * 100.0


def is_regression(current: float, previous: float, threshold: float = DIGEST_REGRESSION_PCT) -> bool:
    """True when ``current`` moved more than ``threshold`` percent vs. ``previous``."""
    return abs(pct_change(current, previous)) > threshold


def regression_marker(flagged: bool) -> str:
    return f" `{DIGEST_REGRESSION_MARKER}`" if flagged else ""


@dataclass
class TypeLatency:
    """Latency profile for a single task type."""

    name: str
    count: int
    p50_ms: float
    p95_ms: float


@dataclass
class DigestMetrics:
    """Everything the daily digest widget needs for one day."""

    day: date
    tasks_today: int
    verified_success_rate: float
    soft_failure_rate: float
    top_types: list[TypeLatency] = field(default_factory=list)
    token_cost_total: float = 0.0
    token_cost_median: float = 0.0
    retry_rate: float = 0.0
    kb_size: int = 0
    kb_delta: int = 0
    soft_failure_trend: list[float] = field(default_factory=list)
    previous: Mapping[str, Any] = field(default_factory=dict)

    def regressions(self) -> list[str]:
        """Names of metrics that moved more than the regression threshold."""
        prev = self.previous or {}
        flagged: list[str] = []
        checks = (
            ("tasks_today", self.tasks_today),
            ("verified_success_rate", self.verified_success_rate),
            ("soft_failure_rate", self.soft_failure_rate),
            ("token_cost_total", self.token_cost_total),
            ("token_cost_median", self.token_cost_median),
            ("retry_rate", self.retry_rate),
            ("kb_size", self.kb_size),
        )
        for name, value in checks:
            if is_regression(float(value), float(prev.get(name, 0.0))):
                flagged.append(name)
        return flagged

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_version": DIGEST_SCHEMA_VERSION,
            "kind": "daily_digest",
            "day": self.day.isoformat(),
            "tasks_today": self.tasks_today,
            "verified_success_rate": round(self.verified_success_rate, 4),
            "soft_failure_rate": round(self.soft_failure_rate, 4),
            "top_types": [
                {
                    "name": t.name,
                    "count": t.count,
                    "p50_ms": round(t.p50_ms, 2),
                    "p95_ms": round(t.p95_ms, 2),
                }
                for t in self.top_types
            ],
            "token_cost_total": round(self.token_cost_total, 4),
            "token_cost_median": round(self.token_cost_median, 4),
            "retry_rate": round(self.retry_rate, 4),
            "kb_size": self.kb_size,
            "kb_delta": self.kb_delta,
            "soft_failure_sparkline": sparkline(self.soft_failure_trend),
            "regressions": self.regressions(),
        }


def render_digest_markdown(metrics: DigestMetrics) -> str:
    """Render :class:`Digest