"""Near-miss detector and telemetry CLI.

Detects tasks that *succeeded* but showed soft degradation:

  * duration > 2x the 30-day p95 baseline for the task type
  * retry_count >= 1
  * token usage > 3x the median token usage for the task type
  * a fallback path was taken

Each event is appended to ``telemetry/near_misses.jsonl`` with the fields
``{task_id, task_type, metric, observed, baseline, ratio, severity}`` (plus a
UTC ``ts`` used for windowing) and is queryable through the CLI:

    system report near-misses --window 7d --min-severity 2
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

TELEMETRY_DIR = Path("telemetry")
NEAR_MISS_FILE = TELEMETRY_DIR / "near_misses.jsonl"

# --------------------------------------------------------------------------
# Thresholds
# --------------------------------------------------------------------------

# metric -> (multiplier applied to the per-task-type baseline, comparator)
DEFAULT_THRESHOLDS: Dict[str, Dict[str, Any]] = {
    "duration_ms": {"multiplier": 2.0, "op": "gt", "baseline": "p95_30d"},
    "retry_count": {"multiplier": None, "op": "gte", "floor": 1},
    "token_usage": {"multiplier": 3.0, "op": "gt", "baseline": "median"},
    "fallback_path": {"multiplier": None, "op": "eq", "floor": 1},
}

METRIC_ORDER = (
    "duration_ms",
    "retry_count",
    "token_usage",
    "fallback_path",
)

WINDOWS: Dict[str, timedelta] = {
    "1h": timedelta(hours=1),
    "24h": timedelta(hours=24),
    "3d": timedelta(days=3),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
    "90d": timedelta(days=90),
}

# ratio bands per metric -> severity (1 mild, 2 moderate, 3 severe)
SEVERITY_BANDS: Dict[str, Tuple[Tuple[float, int], ...]] = {
    "duration_ms": ((4.0, 3), (2.0, 2), (0.0, 1)),
    "token_usage": ((6.0, 3), (3.0, 2), (0.0, 1)),
    "retry_count": ((4.0, 3), (2.0, 2), (1.0, 1)),
    "fallback_path": ((1.0, 2), (0.0, 1)),
}


def severity_for(metric: str, ratio: Optional[float], observed: Any) -> int:
    """Map a degradation ratio (or raw count) onto a 1..3 severity band."""
    if metric == "retry_count":
        value = float(observed or 0)
    elif metric == "fallback_path":
        value = 1.0 if observed else 0.0
    else:
        value = float(ratio) if ratio is not None else 0.0
    for bound, severity in SEVERITY_BANDS.get(metric, ((0.0, 1),)):
        if value >= bound:
            return severity
    return 1


# --------------------------------------------------------------------------
# Event model
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskResult:
    """A completed task, successful by definition."""

    task_id: str
    task_type: str
    ts: datetime
    retry_count: int = 0
    duration_ms: Optional[float] = None
    token_usage: Optional[int] = None
    fallback_path: bool = False
    recovered: bool = True
    extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class NearMiss:
    task_id: str
    task_type: str
    metric: str
    observed: Any
    baseline: Any
    ratio: Optional[float]
    severity: int
    ts: datetime
    recovered: bool = True

    def to_json(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "task_type": self.task_type,
            "metric": self.metric,
            "observed": self.observed,
            "baseline": self.baseline,
            "ratio": self.ratio,
            "severity": int(self.severity),
            "ts": self.ts.ast