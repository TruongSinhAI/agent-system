```python
"""Near-miss detector and dashboard widget.

A task is a *near miss* when it succeeded but tripped at least one guardrail:

  * duration      > 3x the 7-day median duration for that task type
  * tool_calls    > 2x the 7-day median tool-call count for that task type
  * retry         a retry occurred within the same task
  * empty_step    an intermediate step returned an empty result
  * fallback      a fallback path was taken

Near misses are appended to ``telemetry/near_misses.jsonl`` (one JSON object per
line) and surfaced by the ``dashboard near-misses`` widget: the top 10 task
types by near-miss rate, each with a 7-day sparkline.
"""

from __future__ import annotations

import json
import os
import statistics
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, Iterable, List, Optional, Sequence

TELEMETRY_DIR = Path(os.environ.get("TELEMETRY_DIR", "telemetry"))
NEAR_MISS_LOG = TELEMETRY_DIR / "near_misses.jsonl"

DURATION_MULT = 3.0
TOOL_CALL_MULT = 2.0
MEDIAN_WINDOW_DAYS = 7
SPARKLINE_DAYS = 7
TOP_N_TASK_TYPES = 10
SPARKLINE_BUCKETS = 7

GUARDRAILS = ("duration", "tool_calls", "retry", "empty_step", "fallback")


# --------------------------------------------------------------------------- #
# Events
# --------------------------------------------------------------------------- #
@dataclass
class Step:
    """An intermediate step inside a task."""

    name: str
    result_count: int = 0
    is_fallback: bool = False


@dataclass
class TaskEvent:
    """A completed task as observed by the runner."""

    task_id: str
    task_type: str
    duration_s: float
    tool_calls: int
    retries: int = 0
    steps: Sequence[Step] = field(default_factory=list)
    succeeded: bool = True
    started_at: Optional[datetime] = None

    def __post_init__(self) -> None:
        if self.started_at is None:
            self.started_at = datetime.now(timezone.utc)

    @property
    def has_retry(self) -> bool:
        return self.retries > 0

    @property
    def has_empty_step(self) -> bool:
        return any(s.result_count == 0 for s in self.steps)

    @property
    def has_fallback(self) -> bool:
        return any(s.is_fallback for s in self.steps)


# --------------------------------------------------------------------------- #
# Medians
# --------------------------------------------------------------------------- #
class MedianTracker:
    """Rolling per-task-type medians over a trailing window of days."""

    def __init__(self, window_days: int = MEDIAN_WINDOW_DAYS) -> None:
        self.window = timedelta(days=window_days)
        self._durations: Dict[str, Deque[tuple[datetime, float]]] = defaultdict(deque)
        self._tool_calls: Dict[str, Deque[tuple[datetime, int]]] = defaultdict(deque)

    def _prune(self, q: Deque, cutoff: datetime) -> None:
        while q and q[0][0] < cutoff:
            q.popleft()

    def observe(self, event: TaskEvent) -> None:
        cutoff = event.started_at - self.window
        self._durations[event.task_type].append((event.started_at, event.duration_s))
        self._prune(self._durations[event.task_type], cutoff)
        self._tool_calls[event.task_type].append((event.started_at, event.tool_calls))
        self._prune(self._tool_calls[event.task_type], cutoff)

    def median_duration(self, task_type: str, at: datetime) -> Optional[float]:
        self._prune(self._durations[task_type], at - self.window)
        values = [v for _, v in self._durations[task_type]]
        return statistics.median(values) if values else None

    def median_tool_calls(self, task_type: str, at: datetime) -> Optional[float]:
        self._prune(self._tool_calls[task_type], at - self.window)
        values = [v for _, v in self._tool_calls[task_type]]
        return statistics.median(values) if values else None


# --------------------------------------------------------------------------- #
# Detector
# --------------------------------------------------------------------------- #
class NearMissDetector:
    """Evaluates guardrails and appends near misses to the telemetry log."""

    def __init__(
        self,
        log_path: Path = NEAR_MISS_LOG,
        tracker: Optional[MedianTracker] = None,
    ) -> None:
        self.log_path = log_path
        self.tracker = tracker or MedianTracker()
        self._counts: Dict[str, int] = defaultdict(int)

    def evaluate(self, event: TaskEvent) -> Optional[Dict[str, Any]]:
        if not event.succeeded:
            return None

        med_dur = self.tracker.median_duration(event.task_type, event.started_at)
        med_tools = self.tracker.median_tool_calls(event.task_type, event.started_at)

        tripped: List[str] = []
        detail: Dict[str, Any] = {}

        if med_dur and med_dur > 0 and event.duration_s > DURATION_MULT * med_dur:
            tripped.append("duration")
            detail["duration_s"] = event.duration_s
            detail["duration_median_s"] = med_dur
        if med_tools is not None and event.tool_calls > TOOL_CALL_MULT * med_tools:
            tripped.append("tool_calls")
            detail["tool_calls"] = event.tool_calls
            detail["tool_calls_median"] = med_tools
        if event.has_retry:
            tripped.append("retry")
            detail["retries"] = event.retries
        if event.has_empty_step:
            tripped.append("empty_step")
            detail["empty_steps"] = [s.name for s in event.steps if s.result_count == 0]
        if event.has_fallback:
            tripped.append("fallback")
            detail["fallback_steps"] = [s.name for s in event.steps if s.is_fallback]

        record = None
        if tripped:
            record = {
                "ts": event.started_at.isoformat(),
                "task_id": event.task_id,
                "task_type": event.task_type,
                "guardrails": tripped,
                "duration_s": event.duration_s,
                "tool_calls": event.tool_calls,
                "detail": detail,
            }
            self._append(record)
            self._counts[event.task_type] += 1

        self.tracker.observe(event)
        return record

    def _append(self, record: Dict[str, Any]) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")


# --------------------------------------------------------------------------- #
# Widget
# --------------------------------------------------------------------------- #
SPARKLINE_GLYPHS = " .:-=+*#%"


def _sparkline(values: Sequence[float]) -> str:
    if not values:
        return ""
    peak = max(values) or 1.0
    return "".join(
        SPARKLINE_GLYPHS[min(len(SPARKLINE_GLYPHS) - 1, int(v / peak * (len(SPARKLINE_GLYPHS) - 1)))]
        for v in values
    )


def read_near_misses(path: Path = NEAR_MISS_LOG) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    records = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                records.append(json