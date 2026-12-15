```python
"""
metrics_collector.py — extended metrics collector.

Extends the previous binary success/failure collector to record, per task:

  * wall_clock_duration_ms
  * latency percentiles (p50 / p95) rolled up per day
  * tool_call_count
  * retry_count
  * token / cost estimate (prompt + completion tokens, USD)
  * near_miss flag

A task is a *near miss* when it succeeded but any of the following held:
  - retry_count >= 1
  - a fallback path was taken (tool fallback, model fallback, cache fallback)
  - wall_clock_duration_ms exceeded the soft duration threshold

Persistence: metrics/daily/YYYY-MM-DD.json (one file per UTC day, atomic write,
append-safe merge).

Exposure: `metrics report` (CLI) prints a daily/weekly summary.

Dashboard widgets (data providers consumed by the dashboard renderer):
  1. latency trend sparkline
  2. retry-rate trend
  3. cost-per-task trend
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

METRICS_ROOT = Path(os.environ.get("METRICS_ROOT", "metrics"))
DAILY_DIR = METRICS_ROOT / "daily"

# Soft duration threshold: tasks slower than this are flagged as near misses.
SOFT_DURATION_THRESHOLD_MS = float(
    os.environ.get("METRICS_SOFT_DURATION_MS", "15000")
)

# Cost table: USD per 1K tokens, keyed by model id.
COST_PER_1K_TOKENS: Dict[str, Dict[str, float]] = {
    "default": {"prompt": 0.0010, "completion": 0.0020},
    "gpt-4o": {"prompt": 0.0025, "completion": 0.0100},
    "gpt-4o-mini": {"prompt": 0.00015, "completion": 0.0006},
    "claude-sonnet": {"prompt": 0.0030, "completion": 0.0150},
}

SCHEMA_VERSION = 2


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass
class TaskRecord:
    """One observed task execution."""

    task_id: str
    ts: str  # ISO-8601 UTC
    success: bool
    wall_clock_duration_ms: float
    tool_call_count: int = 0
    retry_count: int = 0
    used_fallback: bool = False
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model: str = "default"
    task_type: str = "unknown"
    near_miss: bool = False
    near_miss_reasons: List[str] = field(default_factory=list)

    def cost_usd(self) -> float:
        table = COST_PER_1K_TOKENS.get(self.model, COST_PER_1K_TOKENS["default"])
        return (
            self.prompt_tokens / 1000.0 * table["prompt"]
            + self.completion_tokens / 1000.0 * table["completion"]
        )

    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass
class DailyMetrics:
    """Aggregated metrics for a single UTC day."""

    date: str
    task_count: int = 0
    success_count: int = 0
    failure_count: int = 0
    total_duration_ms: float = 0.0
    total_tool_calls: int = 0
    total_retries: int = 0
    total_tokens: int = 0
    total_cost_usd: float = 0.0
    near_miss_count: int = 0
    durations_ms: List[float] = field(default_factory=list)
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    avg_duration_ms: float = 0.0
    retry_rate: float = 0.0
    near_miss_rate: float = 0.0
    cost_per_task_usd: float = 0.0
    by_task_type: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def recompute(self) -> None:
        n = max(self.task_count, 0)
        self.avg_duration_ms = (self.total_duration_ms / n) if n else 0.0
        self.p50_ms = _percentile(self.durations_ms, 50)
        self.p95_ms = _percentile(self.durations_ms, 95)
        self.retry_rate = (self.total_retries / n) if n else 0.0
        self.near_miss_rate = (self.near_miss_count / n) if n else 0.0
        self.cost_per_task_usd = (self.total_cost_usd / n) if n else 0.0


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    k = (len(ordered) - 1) * (pct / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(ordered) - 1)
    frac = k - lo
    return float(ordered[lo] * (1 - frac) + ordered[hi] * frac)


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Collector
# --------------------------------------------------------------------------


class MetricsCollector:
    """Records per-task metrics and persists them to metrics/daily/*.json."""

    def __init__(
        self,
        root: Path = DAILY_DIR,
        soft_duration_threshold_ms: float = SOFT_DURATION_THRESHOLD_MS,
    ) -> None:
        self.root = Path(root)
        self.soft_duration_threshold_ms = soft_duration_threshold_ms

    # -- recording ---------------------------------------------------------

    def record(
        self,
        *,
        success: bool,
        wall_clock_duration_ms: float,
        tool_call_count: int = 0,
        retry_count: int = 0,
        used_fallback: bool = False,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        model: str = "default",
        task_type: str = "unknown",
        task_id: Optional[str] = None,
        ts: Optional[str] = None,
    ) -> TaskRecord:
        reasons: List[str] = []
        if success:
            if retry_count >= 1:
                reasons.append("retry")
            if used_fallback:
                reasons.append("fallback")
            if wall_clock_duration_ms > self.soft_duration_threshold_ms:
                reasons.append("slow")

        rec = TaskRecord(
            task_id=task_id or uuid.uuid4().hex,
            ts=ts or datetime.now(timezone.utc).isoformat(),
            success=success,
            wall_clock_duration_ms=wall_clock_duration_ms,
            tool_call_count=tool_call_count,
            retry_count=retry_count,
            used_fallback=used_fallback,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model=model,
            task_type=task_type,
            near_miss=success and bool(reasons),
            near_miss_reasons=reasons,
        )
        self._persist(rec)
        return rec

    # -- persistence -------------------------------------------------------

    def _path