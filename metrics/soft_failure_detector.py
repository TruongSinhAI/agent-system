```python
"""metrics.py — task telemetry, near-miss detection, and reporting.

Adds a near-miss detector so that '100% success' stops being the only signal.

Every completed task is scored on five near-miss signals:

  1. retry_count > 0
  2. tool_call_count > 1.5 * median(tool_call_count) for that task_type
  3. duration > p90(duration) for that task_type
  4. output_validation produced warnings
  5. self-reported confidence < 0.7

Any task whose weighted score exceeds SOFT_FAILURE_THRESHOLD is appended to
``metrics/soft_failures.jsonl`` and surfaced as ``soft failures: N`` alongside
the success rate.

``metrics report`` prints success rate, soft-failure rate, p50/p90 latency and
mean tokens per task, grouped by task_type.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

METRICS_DIR = os.environ.get("METRICS_DIR", "metrics")
TASKS_LOG = os.path.join(METRICS_DIR, "tasks.jsonl")
SOFT_FAILURES_LOG = os.path.join(METRICS_DIR, "soft_failures.jsonl")

SOFT_FAILURE_THRESHOLD = 2.0          # weighted score above this => soft failure
TOOL_CALL_MULT = 1.5                  # 1.5x median tool calls for the task_type
CONFIDENCE_FLOOR = 0.7                # self-reported confidence below this

# Weights per signal. Deliberately unequal: a retry is a stronger near-miss
# than a merely low confidence score.
WEIGHTS = {
    "retry": 1.0,
    "tool_calls": 1.0,
    "duration": 1.0,
    "validation_warnings": 0.5,
    "low_confidence": 0.5,
}

# Latency percentiles reported by `metrics report`.
LATENCY_PERCENTILES = (50, 90)


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------

@dataclass
class TaskRecord:
    """One completed task, as handed to the metrics layer."""

    task_id: str
    task_type: str
    success: bool
    duration_s: float
    tool_call_count: int
    retry_count: int = 0
    tokens: int = 0
    confidence: float = 1.0
    validation_warnings: List[str] = field(default_factory=list)
    started_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["validation_warning_count"] = len(self.validation_warnings)
        return d


# --------------------------------------------------------------------------
# Small statistics helpers
# --------------------------------------------------------------------------

def _percentile(values: Sequence[float], pct: float) -> float:
    """Nearest-rank-free linear-interpolated percentile; 0.0 on empty input."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(ordered[int(pos)])
    frac = pos - lo
    return float(ordered[lo] * (1 - frac) + ordered[hi] * frac)


def _median(values: Sequence[float]) -> float:
    return float(statistics.median(values)) if values else 0.0


def _mean(values: Sequence[float]) -> float:
    return float(sum(values) / len(values)) if values else 0.0


# --------------------------------------------------------------------------
# Baselines: medians and p90s are computed per task_type from history
# --------------------------------------------------------------------------

class Baselines:
    """Per-task_type median tool calls and p90 duration, from past tasks."""

    def __init__(self, records: Iterable[TaskRecord] = ()) -> None:
        self._records: Dict[str, List[TaskRecord]] = defaultdict(list)
        for rec in records:
            self._records[rec.task_type].append(rec)

    @classmethod
    def from_log(cls, path: str = TASKS_LOG) -> "Baselines":
        records: List[TaskRecord] = []
        if not os.path.exists(path):
            return cls()
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(TaskRecord(**json.loads(line)))
                except TypeError:
                    continue
        return cls(records)

    def median_tool_calls(self, task_type: str) -> float:
        return _median([r.tool_call_count for r in self._records.get(task_type, [])])

    def p90_duration(self, task_type: str) -> float:
        return _percentile([r.duration_s for r in self._records.get(task_type, [])], 90)


# --------------------------------------------------------------------------
# Near-miss detector
# --------------------------------------------------------------------------

@dataclass
class NearMiss:
    task_id: str
    task_type: str
    score: float
    signals: Dict[str, float]
    detail: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "task_type": self.task_type,
            "score": round(self.score, 3),
            "signals": self.signals,
            "detail": self.detail,
            "recorded_at": time.time(),
        }


def score_task(
    record: TaskRecord,
    baselines: Baselines,
    *,
    tool_call_mult: float = TOOL_CALL_MULT,
    confidence_floor: float = CONFIDENCE_FLOOR,
) -> NearMiss:
    """Score one completed task on the five near-miss signals."""
    median_tools = baselines.median_tool_calls(record.task_type)
    p90_dur = baselines.p90_duration(record.task_type)

    signals: Dict[str, float] = {}
    detail: Dict[str, Any] = {}

    # 1. retries
    if record.retry_count > 0:
        signals["retry"] = WEIGHTS["retry"]
        detail["retry_count"] = record.retry_count

    # 2. tool calls vs 1.5x median for this task_type
    tool_ceiling = median_tools * tool_call_mult
    if median_tools > 0 and record.tool_call_count > tool_ceiling:
        signals["tool_calls"] = WEIGHTS["tool_calls"]
        detail["tool_call_count"] = record.tool_call_count
        detail["tool_call_ceiling"] = round(tool_ceiling, 2)

    # 3. duration vs p90 for this task_type
    if p90_dur > 0 and record.duration_s > p90_dur:
        signals["duration"] = WEIGHTS["duration"]
        detail["duration_s"] = round(record.duration_s, 3)
        detail["p90_duration_s"] = round(p90_dur, 3)

    # 4. output validation warnings
    if record.validation_warnings:
        signals["validation_warnings"] = WEIGHTS["validation_warnings"]
        detail["validation_warnings"] = list(record.validation_warnings)

    # 5. self-reported confidence
    if record.confidence < confidence_floor:
        signals["low_confidence"] = WEIGHTS["low_confidence"]
        detail["confidence"] = record.confidence

    return NearMiss(
        task_id=record.task_id,
        task_type=record.task_type,
        score=sum(signals.values()),
        signals=signals,
        detail=detail,
    )


# --------------------------------------------------------------------------
# Store: appends tasks, logs soft failures, aggregates for reporting
# --------------------------------------------------------------------------

class MetricsStore:
    def __init__(
        self,
        tasks_path: str = TASKS_LOG,
        soft_failures_path: str = SOFT_FAILURES_LOG,
        baselines: Optional[Baselines] = None,
    ) -> None:
        self.tasks_path = tasks_path
        self.soft_failures_path = soft_failures_path
        self.baselines = baselines if baselines is not None else Baselines.from_log(tasks_path)

    # -- writing ---------------------------------------------------------