```python
"""
Metrics recorder for agent task execution.

Expands the previous binary success/failure tracking into a per-task
observability record:

  * latency_ms        -> aggregated daily as p50 / p95 / p99
  * token_cost        -> prompt + completion tokens, plus monetary cost
  * tool_call_count   -> number of tool invocations during the task
  * retry_count       -> number of attempts before the successful (or final) one
  * self_reported_confidence -> model-declared confidence, 0.0 - 1.0

On top of the raw records this module produces:

  * `health()`   -> a report that distinguishes *signals*, not just failure
                    counts.  Notably it surfaces
                      - "high latency but 100% success"
                      - "succeeded only after retries"
                    as first-class findings.
  * dashboard widgets:
                      - `slowest_tasks()`
                      - `retry_hotspots()`
"""

from __future__ import annotations

import math
import time
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

#: Latency above which a task is considered "slow" for signal purposes (ms).
HIGH_LATENCY_MS = 5_000

#: Latency above which a task is considered "very slow" (ms).
VERY_SLOW_LATENCY_MS = 15_000

#: A task that retried at least this many times is a retry hotspot.
RETRY_HOTSPOT_THRESHOLD = 2

#: Share of tasks that had to retry before the report calls it a pattern.
RETRY_PATTERN_SHARE = 0.20

#: Confidence below which we consider the model uncertain about its own answer.
LOW_CONFIDENCE = 0.50

#: Per-million-token pricing used to derive monetary cost.  Override via
#: `MetricsRecorder(cost_per_mtok=...)`.
DEFAULT_COST_PER_MTOK = {
    "input": 3.0,
    "output": 15.0,
}


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------


@dataclass
class TaskRecord:
    """One completed task execution."""

    task_id: str
    task_type: str
    started_at: datetime
    latency_ms: float
    success: bool
    retry_count: int = 0
    tool_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    self_reported_confidence: Optional[float] = None
    error: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    # -- derived ---------------------------------------------------------

    @property
    def day(self) -> date:
        return self.started_at.astimezone(timezone.utc).date()

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def attempts(self) -> int:
        return self.retry_count + 1

    @property
    def succeeded_after_retry(self) -> bool:
        return self.success and self.retry_count > 0

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["started_at"] = self.started_at.isoformat()
        d["total_tokens"] = self.total_tokens
        d["attempts"] = self.attempts
        return d


# --------------------------------------------------------------------------
# Recorder
# --------------------------------------------------------------------------


class MetricsRecorder:
    """Accumulates `TaskRecord`s and answers health / dashboard questions."""

    def __init__(
        self,
        cost_per_mtok: Optional[Dict[str, float]] = None,
        clock=time.time,
    ) -> None:
        self._records: List[TaskRecord] = []
        self._cost = dict(cost_per_mtok or DEFAULT_COST_PER_MTOK)
        self._clock = clock

    # -- recording --------------------------------------------------------

    def record(
        self,
        task_id: str,
        task_type: str,
        latency_ms: float,
        success: bool,
        retry_count: int = 0,
        tool_call_count: int = 0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        self_reported_confidence: Optional[float] = None,
        error: Optional[str] = None,
        started_at: Optional[datetime] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> TaskRecord:
        rec = TaskRecord(
            task_id=task_id,
            task_type=task_type,
            started_at=started_at or datetime.now(timezone.utc),
            latency_ms=float(latency_ms),
            success=bool(success),
            retry_count=max(0, int(retry_count)),
            tool_call_count=max(0, int(tool_call_count)),
            prompt_tokens=max(0, int(prompt_tokens)),
            completion_tokens=max(0, int(completion_tokens)),
            self_reported_confidence=(
                None
                if self_reported_confidence is None
                else min(1.0, max(0.0, float(self_reported_confidence)))
            ),
            error=error,
            metadata=dict(metadata or {}),
        )
        self._records.append(rec)
        return rec

    def timed(self, task_id: str, task_type: str, fn, **kwargs) -> TaskRecord:
        """Run `fn` and record its wall-clock latency as a task."""
        t0 = self._clock()
        try:
            fn()
            success, error = True, None
        except Exception as exc:  # noqa: BLE001
            success, error = False, f"{type(exc).__name__}: {exc}"
        return self.record(
            task_id=task_id,
            task_type=task_type,
            latency_ms=(self._clock() - t0) * 1000.0,
            success=success,
            error=error,
            **kwargs,
        )

    # -- access -----------------------------------------------------------

    @property
    def records(self) -> List[TaskRecord]:
        return list(self._records)

    def for_day(self, day: Optional[date] = None) -> List[TaskRecord]:
        if day is None:
            return list(self._records)
        return [r for r in self._records if r.day == day]

    def clear(self) -> None:
        self._records.clear()

    # -- aggregation ------------------------------------------------------

    def latency_percentiles(self, records: Sequence[TaskRecord]) -> Dict[str, float]:
        values = sorted(r.latency_ms for r in records)
        if not values:
            return {"p50": 0.0, "p95": 0.0, "p99": 0.0, "n": 0}
        return {
            "p50": _percentile(values, 50),
            "p95": _percentile(values, 95),
            "p99": _percentile(values, 99),
            "n": len(values),
        }

    def daily_rollup(self) -> Dict[str, Dict[str, Any]]:
        """Per-day latency percentiles plus cost / retry / confidence totals."""
        by_day: Dict[date, List[TaskRecord]] = defaultdict(list)
        for r in self._records:
            by_day[r.day].append(r)

        out: Dict[str, Dict[str, Any]] = {}
        for day, recs in sorted(by_day.items()):
            ok = [r for r in recs if r.success]
            confs = [r.self_reported_confidence for r in recs if r.self_reported_confidence is not None]
            out[day.isoformat()] = {
                "tasks": len(recs),
                "successes": len(ok),
                "success_rate": (len(ok) / len(recs)) if recs else 0.0,
                "latency_ms": self.latency_percentiles(recs),
                "token_cost": {
                    "prompt_tokens": sum(r.prompt_tokens for r in recs),
                    "completion_tokens": sum(r.completion_tokens for r in recs),
                    "total_tokens": sum(r.total_tokens for r in recs),
                    "usd": self.cost_usd(recs),
                },
                "tool_calls": sum(r.tool_call_count for r in recs),
                "retries": sum(r.retry_count for r in recs),
                "retried_tasks": sum(1 for r in recs if