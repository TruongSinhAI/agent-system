```python
"""Task execution logging with a soft-failure ('degraded') tier.

A task that completes without hard failure is still flagged `degraded` when any
of the following soft-failure signals fire:

  * tool_retry          -- the task retried a tool call at least once
  * empty_payload       -- the task returned an empty or partial payload
  * slow_2x_median      -- duration exceeded 2x the median duration for its task type
  * schema_warning      -- the task completed with a schema-validation warning

Degraded tasks are appended to `task_log.jsonl` with status='degraded' and are
counted per day so the dashboard header can render `degradations: N` next to the
success rate.
"""

from __future__ import annotations

import json
import os
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

TASK_LOG_PATH = os.environ.get("TASK_LOG_PATH", "task_log.jsonl")

SLOW_FACTOR = 2.0
MIN_SAMPLES_FOR_MEDIAN = 5

REASON_TOOL_RETRY = "tool_retry"
REASON_EMPTY_PAYLOAD = "empty_payload"
REASON_SLOW = "slow_2x_median"
REASON_SCHEMA_WARNING = "schema_warning"

STATUS_OK = "ok"
STATUS_DEGRADED = "degraded"
STATUS_FAILED = "failed"


@dataclass
class TaskResult:
    task_id: str
    task_type: str
    duration_s: float
    payload: Any = None
    payload_complete: bool = True
    tool_retries: int = 0
    schema_warning: Optional[str] = None
    hard_failed: bool = False
    error: Optional[str] = None
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def day(self) -> str:
        return self.started_at.astimezone(timezone.utc).date().isoformat()


def _is_empty_or_partial(payload: Any, complete: bool) -> bool:
    if not complete:
        return True
    if payload is None:
        return True
    if isinstance(payload, (str, list, dict, tuple, set)) and len(payload) == 0:
        return True
    return False


class MedianTracker:
    """Rolling per-task-type duration medians, used for the 2x slow threshold."""

    def __init__(self) -> None:
        self._samples: Dict[str, List[float]] = defaultdict(list)

    def observe(self, task_type: str, duration_s: float) -> None:
        self._samples[task_type].append(duration_s)

    def median(self, task_type: str) -> Optional[float]:
        samples = self._samples.get(task_type)
        if not samples or len(samples) < MIN_SAMPLES_FOR_MEDIAN:
            return None
        return statistics.median(samples)

    def threshold(self, task_type: str) -> Optional[float]:
        med = self.median(task_type)
        return None if med is None else med * SLOW_FACTOR


_median_tracker = MedianTracker()


def classify(result: TaskResult) -> Dict[str, Any]:
    """Return {'status', 'reasons', 'median_s', 'threshold_s'} for a task result."""
    reasons: List[str] = []

    if result.tool_retries > 0:
        reasons.append(REASON_TOOL_RETRY)

    if _is_empty_or_partial(result.payload, result.payload_complete):
        reasons.append(REASON_EMPTY_PAYLOAD)

    threshold = _median_tracker.threshold(result.task_type)
    if threshold is not None and result.duration_s > threshold:
        reasons.append(REASON_SLOW)

    if result.schema_warning:
        reasons.append(REASON_SCHEMA_WARNING)

    if result.hard_failed:
        status = STATUS_FAILED
    elif reasons:
        status = STATUS_DEGRADED
    else:
        status = STATUS_OK

    return {
        "status": status,
        "reasons": reasons,
        "median_s": _median_tracker.median(result.task_type),
        "threshold_s": threshold,
    }


def record(result: TaskResult) -> Dict[str, Any]:
    """Classify, log to task_log.jsonl, and update the duration medians."""
    verdict = classify(result)

    entry = {
        "ts": result.started_at.astimezone(timezone.utc).isoformat(),
        "day": result.day,
        "task_id": result.task_id,
        "task_type": result.task_type,
        "duration_s": round(result.duration_s, 3),
        "status": verdict["status"],
        "reasons": verdict["reasons"],
        "tool_retries": result.tool_retries,
        "payload_complete": result.payload_complete,
        "schema_warning": result.schema_warning,
        "error": result.error,
    }

    with open(TASK_LOG_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    if not result.hard_failed:
        _median_tracker.observe(result.task_type, result.duration_s)

    return entry


def daily_degradations(day: Optional[str] = None) -> int:
    """Count status='degraded' entries for `day` (defaults to today, UTC)."""
    day = day or date.today().isoformat()
    count = 0
    if not os.path.exists(TASK_LOG_PATH):
        return 0
    with open(TASK_LOG_PATH, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("day") == day and entry.get("status") == STATUS_DEGRADED:
                count += 1
    return count


def daily_success_rate(day: Optional[str] = None) -> Optional[float]:
    """Success rate = ok / (ok + failed) for the given day, as a percentage."""
    day = day or date.today().isoformat()
    ok = failed = 0
    if not os.path.exists(TASK_LOG_PATH):
        return None
    with open(TASK_LOG_PATH, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("day") != day:
                continue
            if entry.get("status") == STATUS_OK:
                ok += 1
            elif entry.get("status") == STATUS_FAILED:
                failed += 1
    total = ok + failed
    return None if total == 0 else round(100.0 * ok / total, 1)


def render_dashboard_header(day: Optional[str] = None) -> str:
    """Header line: success rate followed by the daily degradations counter."""
    rate = daily_success_rate(day)
    rate_text = "n/a" if rate is None else f"{rate}%"
    return f"success rate: {rate_text} | degradations: {daily_degradations(day)}"


def run(result: TaskResult) -> Dict[str, Any]:
    return record(result)


def summarize(reasons: Iterable[str]) -> str:
    return ",".join(sorted(set(reasons))) or "none"
```