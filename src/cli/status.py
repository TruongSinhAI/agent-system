```python
#!/usr/bin/env python3
"""
status.py -- system status reporting for the agent task harness.

Adds:
  * `status` CLI command  (cmd_status)
  * dashboard widget      (render_status_widget)

Reports the operational dimensions that were previously missing from the data:

  1. throughput        tasks/day + 7-day trend sparkline
  2. latency           p50 / p95 / p99 per task_type
  3. cost              tokens + estimated $ per task and per day
  4. retry rate        retries / total attempts, per task_type and overall
  5. tool calls        distribution of tool-call counts per task
  6. knowledge base    growth curve (entries added/week) + top-10 most reused
  7. verification      verified vs unverified split from the verification gate

Flags:
  --window   rolling window for aggregation (default 7d)
  --watch    refresh every 30 seconds
  --export   emit machine-readable output for external monitoring (json)

Fails loudly (non-zero exit) if:
  * any metric resolves to null / undefined, or
  * the task log has not been written to within the last hour.

Exit codes:
  0  ok
  1  freshness violation (task log stale > 1h)
  2  null / missing metric
  3  task log unreadable or malformed
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

DEFAULT_TASK_LOG = os.environ.get(
    "AGENT_TASK_LOG", os.path.join(os.path.expanduser("~"), ".agent", "tasks.jsonl")
)
DEFAULT_WINDOW = "7d"
STALENESS_LIMIT_SECONDS = 60 * 60          # 1 hour
WATCH_INTERVAL_SECONDS = 30
SPARKLINE_WIDTH = 7

# USD per 1K tokens, by model tier.  Override via AGENT_COST_TABLE (json).
DEFAULT_COST_TABLE: Dict[str, Dict[str, float]] = {
    "default": {"input": 0.003, "output": 0.015},
    "large": {"input": 0.010, "output": 0.030},
    "small": {"input": 0.0005, "output": 0.002},
}

EXIT_OK = 0
EXIT_STALE_LOG = 1
EXIT_NULL_METRIC = 2
EXIT_BAD_LOG = 3

SPARKLINE_RAMP = " .:-=+*#%@"


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------


class StatusError(Exception):
    """Base class; carries the process exit code."""

    exit_code = EXIT_BAD_LOG


class StaleTaskLogError(StatusError):
    exit_code = EXIT_STALE_LOG


class NullMetricError(StatusError):
    exit_code = EXIT_NULL_METRIC


class TaskLogError(StatusError):
    exit_code = EXIT_BAD_LOG


# --------------------------------------------------------------------------
# window parsing
# --------------------------------------------------------------------------

_WINDOW_UNITS = {
    "m": timedelta(minutes=1),
    "h": timedelta(hours=1),
    "d": timedelta(days=1),
    "w": timedelta(weeks=1),
}


def parse_window(spec: str) -> timedelta:
    """Parse '30m', '12h', '7d', '2w' into a timedelta."""
    spec = (spec or "").strip().lower()
    if not spec:
        raise ValueError("empty window specification")
    unit = spec[-1]
    if unit not in _WINDOW_UNITS:
        raise ValueError(
            f"invalid window {spec!r}: expected a suffix of m/h/d/w"
        )
    try:
        magnitude = int(spec[:-1])
    except ValueError as exc:
        raise ValueError(f"invalid window {spec!r}: {exc}") from exc
    if magnitude <= 0:
        raise ValueError(f"invalid window {spec!r}: magnitude must be positive")
    return _WINDOW_UNITS[unit] * magnitude


# --------------------------------------------------------------------------
# statistics helpers
# --------------------------------------------------------------------------


def percentile(values: Sequence[float], pct: float) -> Optional[float]:
    """Linear-interpolated percentile.  Returns None for an empty input."""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * (pct / 100.0)
    low = int(math.floor(pos))
    high = int(math.ceil(pos))
    if low == high:
        return ordered[low]
    frac = pos - low
    return ordered[low] * (1 - frac) + ordered[high] * frac


def sparkline(values: Sequence[Optional[float]], width: int = SPARKLINE_WIDTH) -> str:
    """Render a trailing slice of `values` as a unicode block sparkline."""
    tail = list(values)[-width:]
    if not tail:
        return ""
    numeric = [v for v in tail if v is not None]
    if not numeric:
        return SPARKLINE_RAMP[0] * len(tail)
    lo, hi = min(numeric), max(numeric)
    span = hi - lo
    cells = []
    for v in tail:
        if v is None:
            cells.append(SPARKLINE_RAMP[0])
            continue
        if span <= 0:
            idx = len(SPARKLINE_RAMP) - 1
        else:
            idx = int(round(((v - lo) / span) * (len(SPARKLINE_RAMP) - 1)))
        cells.append(SPARKLINE_RAMP[min(max(idx, 0), len(SPARKLINE_RAMP) - 1)])
    return "".join(cells)


def require(metric: Any, name: str) -> Any:
    """Fail loudly on null / undefined / NaN metrics."""
    if metric is None:
        raise NullMetricError(f"metric {name!r} is null")
    if isinstance(metric, float) and math.isnan(metric):
        raise NullMetricError(f"metric {name!r} is NaN")
    return metric


# --------------------------------------------------------------------------
# task log ingestion
# --------------------------------------------------------------------------


@dataclass
class TaskRecord:
    """One normalized row from the task log."""

    task_id: str
    task_type: str
    started_at: datetime
    finished_at: Optional[datetime]
    duration_s: Optional[float]
    attempts: int
    tool_calls: int
    tokens_in: int
    tokens_out: int
    model_tier: str
    verified: Optional[bool]
    kb_entries: List[str] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def cost_usd(self) -> float:
        table = COST_TABLE.get(self.model_tier) or COST_TABLE["default"]
        return (
            self.tokens_in / 1000.0 * table["input"]
            + self.tokens_out / 1000.0 * table["output"]
        )

    @property
    def retry_rate(self) -> float:
        return max(self.attempts - 1, 0) / self.attempts if self.attempts else 0.0


COST_TABLE: Dict[str, Dict[str, float]] = dict(DEFAULT_COST_TABLE)


def load_cost_table(path: Optional[str] = None) -> Dict[str, Dict[str, float]]:
    """Load the USD-per-1K-token table; fall back to defaults on error."""
    path = path or os.environ.get("AGENT_COST_TABLE")
    if not path or not os.path.exists(path):
        return dict(DEFAULT_COST_TABLE)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if not isinstance(loaded, dict):
            raise TaskLogError("cost table must be a JSON object")
        merged = dict(DEFAULT_COST_TABLE)
        for tier, rates in loaded.items():
            if not isinstance(rates, dict):
                continue
            merged[tier] = {
                "input": float(rates.get("input", merged["default"]["input"])),
                "output": float(rates.get("output", merged["default"]["output"])),
            }
        return merged
    except (OSError, ValueError, TypeError) as exc:
        raise TaskLogError(f"cannot read cost table {path!r}: {exc}") from exc


def _parse_ts