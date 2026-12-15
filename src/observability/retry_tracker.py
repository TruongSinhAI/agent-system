"""Near-miss instrumentation for the task executor.

Wraps the task executor to record, per task:

* ``attempts_per_task``   -- how many attempts were needed before a result
* ``latency_percentiles`` -- p50 / p95 / p99 of task latency
* ``soft_failure``        -- True when a task "succeeded" but only via a
  retry, a fallback path, a timeout under 2x budget, or an empty-but-valid
  result.

Records are appended to ``src/observability/metrics.jsonl`` and aggregated by
the ``system health`` CLI command, which prints success rate, retry rate and
p95 latency over 24h / 7d / 30d windows.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------

METRICS_PATH = Path(__file__).with_name("metrics.jsonl")

WINDOWS: Dict[str, timedelta] = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}

SOFT_FAILURE_BUDGET_FACTOR = 2.0


# --------------------------------------------------------------------------
# Record model
# --------------------------------------------------------------------------


@dataclass
class TaskRecord:
    """A single observed task execution."""

    task: str
    ts: float
    duration_ms: float
    attempts: int
    success: bool
    retried: bool = False
    fallback: bool = False
    timed_out_under_budget: bool = False
    empty_but_valid: bool = False
    error: Optional[str] = None

    @property
    def soft_failure(self) -> bool:
        """True when the task succeeded but only through a degraded path."""
        if not self.success:
            return False
        return (
            self.retried
            or self.fallback
            or self.timed_out_under_budget
            or self.empty_but_valid
        )

    def to_json(self) -> Dict[str, Any]:
        return {
            "kind": "task",
            "task": self.task,
            "ts": self.ts,
            "iso": datetime.fromtimestamp(self.ts, timezone.utc).isoformat(),
            "duration_ms": round(self.duration_ms, 3),
            "attempts": self.attempts,
            "success": self.success,
            "retried": self.retried,
            "fallback": self.fallback,
            "timed_out_under_budget": self.timed_out_under_budget,
            "empty_but_valid": self.empty_but_valid,
            "soft_failure": self.soft_failure,
            "error": self.error,
        }


# --------------------------------------------------------------------------
# Recorder
# --------------------------------------------------------------------------


class NearMissRecorder:
    """Appends task records to ``metrics.jsonl`` (thread-safe, best effort)."""

    def __init__(self, path: Path | str = METRICS_PATH) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, rec: TaskRecord) -> None:
        line = json.dumps(rec.to_json(), sort_keys=True)
        try:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:  # never let observability break the executor
            pass


RECORDER = NearMissRecorder()


# --------------------------------------------------------------------------
# Executor wrapper
# --------------------------------------------------------------------------


@dataclass
class ExecutorStats:
    attempts: int = 0
    retried: bool = False
    fallback: bool = False
    timed_out_under_budget: bool = False
    empty_but_valid: bool = False


def wrap_task_executor(
    executor: Callable[..., Any],
    *,
    name: str = "task",
    budget_ms: Optional[float] = None,
    recorder: NearMissRecorder = RECORDER,
) -> Callable[..., Any]:
    """Wrap ``executor`` so every call is measured and classified.

    ``executor`` may return a plain value, or a mapping carrying
    ``attempts`` / ``retried`` / ``fallback`` / ``empty`` hints produced by an
    inner retry loop.  Those hints are honoured when present.
    """

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        started = time.perf_counter()
        stats = ExecutorStats()
        result: Any = None
        error: Optional[str] = None
        success = True

        try:
            result = executor(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - executor errors are data
            success = False
            error = f"{type(exc).__name__}: {exc}"
            stats.retried = bool(getattr(exc, "retried", False))
            stats.timed_out_under_budget = _timeout_under_budget(exc, budget_ms)

        duration_ms = (time.perf_counter() - started) * 1000.0

        if isinstance(result, dict):
            stats.attempts = int(result.get("attempts", 1))
            stats.retried = stats.retried or bool(result.get("retried", False))
            stats.fallback = stats.fallback or bool(result.get("fallback", False))
            stats.empty_but_valid = bool(result.get("empty", False))
        else:
            stats.attempts = 1
            stats.empty_but_valid = _is_empty_but_valid(result)

        if budget_ms and duration_ms < budget_ms / SOFT_FAILURE_BUDGET_FACTOR:
            stats.timed_out_under_budget = stats.timed_out_under_budget

        recorder.record(
            TaskRecord(
                task=name,
                ts=time.time(),
                duration_ms=duration_ms,
                attempts=max(1, stats.attempts),
                success=success,
                retried=stats.retried,
                fallback=stats.fallback,
                timed_out_under_budget=stats.timed_out_under_budget,
                empty_but_valid=stats.empty_but_valid,
                error=error,
            )
        )

        if not success:
            raise
        return result

    wrapper.__name__ = getattr(executor, "__name__", "task")
    wrapper.__doc__ = getattr(executor, "__doc__", None)
    return wrapper


def _is_empty_but_valid(result: Any) -> bool:
    """Empty collections / None-ish payloads that are still a valid result."""
    if result is None:
        return True
    if isinstance(result, (list, tuple, set, dict, str)) and len(result) == 0:
        return True
    return False


def _timeout_under_budget(exc: BaseException, budget_ms: Optional[float]) -> bool:
    if budget_ms is None:
        return False
    deadline = getattr(exc, "deadline_ms", None)
    if isinstance(deadline, (int, float)):
        return deadline < budget_ms * SOFT_FAILURE_BUDGET_FACTOR
    return "timeout" in type(exc).__name__.lower()


# --------------------------------------------------------------------------
# Reading + aggregation
# --------------------------------------------------------------------------


def _read_records(path: Path | str = METRICS_PATH) -> List[Dict[str, Any]]:
    path = Path(path)
    if not path.exists():
        return []
    out: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def percentile(values: Sequence[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * pct / 100.0
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * frac)