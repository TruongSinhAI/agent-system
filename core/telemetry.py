"""Metrics layer for task execution telemetry.

Records one JSON line per task to ``metrics/tasks.jsonl`` and maintains a
rolling daily summary at ``metrics/summary_<date>.json`` containing p50/p95
duration, mean tokens, mean cost, mean self_score, retry rate and a
per-task-type breakdown.  ``report(window='7d')`` prints a today-vs-prior-
window comparison table and flags any metric that regressed by more than 20%.

``dashboard(window='7d')`` (CLI: ``system metrics --dashboard``) renders a
7-day trend of p50/p95 latency, cost per task and mean self_score, and flags
any task type whose p95 latency exceeds 2x its median.
"""

from __future__ import annotations

import json
import math
import os
import statistics
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

METRICS_DIR = Path(os.environ.get("METRICS_DIR", "metrics"))
TASKS_FILE = METRICS_DIR / "tasks.jsonl"
SUMMARY_GLOB = "summary_*.json"

REGRESSION_THRESHOLD = 0.20  # >20% worse than the baseline is a regression

# A task type is flagged when its p95 latency is worse than this multiple of
# its own median latency.
P95_VS_MEDIAN_FLAG = 2.0

# Default window for both ``report`` and ``dashboard``.
DEFAULT_WINDOW = "7d"

# Used to derive cost when a caller does not supply ``cost_usd``.
COST_PER_1K_TOKENS = float(os.environ.get("METRICS_COST_PER_1K_TOKENS", "0.0"))

# Metrics where a larger value is worse.  Everything else is "higher is better".
_HIGHER_IS_WORSE = {
    "p50_duration_ms",
    "p95_duration_ms",
    "mean_tokens",
    "mean_cost_usd",
    "mean_tool_calls",
    "retry_rate",
}

_SPARK_RAMP = " .:-=+*#%@"


# --------------------------------------------------------------------------
# Record
# --------------------------------------------------------------------------
@dataclass
class TaskMetric:
    """A single task's execution metrics."""

    task_id: str
    ts: str
    status: str  # "ok" | "error" | "timeout" | "cancelled"
    duration_ms: float
    tokens_in: int = 0
    tokens_out: int = 0
    tool_calls: int = 0
    retry_count: int = 0
    kb_entry_ids_used: List[str] = field(default_factory=list)
    error_class: Optional[str] = None
    # Post-task reflection score in [0, 1]; ``None`` when the reflection step
    # did not run or did not produce a score.
    self_score: Optional[float] = None
    # Cost consumed by the task in USD.  Derived from tokens when omitted.
    cost_usd: float = 0.0

    def __post_init__(self) -> None:
        if not self.ts:
            self.ts = _now_iso()
        self.kb_entry_ids_used = list(self.kb_entry_ids_used or [])
        self.retry_count = max(0, int(self.retry_count or 0))
        self.self_score = _clamp_score(self.self_score)
        self.cost_usd = float(self.cost_usd) or self.estimated_cost_usd

    # -- serialisation ----------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "TaskMetric":
        known = {f.name for f in fields(cls)}
        data = {k: v for k, v in raw.items() if k in known}
        # Legacy logs used ``retries``; accept it as an alias for retry_count.
        if "retry_count" not in data and "retries" in data:
            data["retry_count"] = data.pop("retries")
        else:
            data.pop("retries", None)
        return cls(**data)

    @classmethod
    def from_json(cls, line: str) -> "TaskMetric":
        return cls.from_dict(json.loads(line))

    # -- derived ----------------------------------------------------------
    @property
    def dt(self) -> datetime:
        return _parse_ts(self.ts)

    @property
    def date(self) -> date:
        return self.dt.date()

    @property
    def total_tokens(self) -> int:
        return int(self.tokens_in) + int(self.tokens_out)

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def retries(self) -> int:
        """Backwards-compatible alias for :attr:`retry_count`."""
