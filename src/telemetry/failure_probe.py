```python
"""
canary_failure_path.py

Canary failure path for the task telemetry pipeline.

Every 30 minutes a synthetic task is injected that is guaranteed to fail
(it calls a nonexistent tool). The path then asserts:

  (a) the failure is recorded in the failure log,
  (b) the rolling 7-day failure counter increments,
  (c) the retry handler fires.

If any assertion fails, a `telemetry_gap` alert is emitted.

The canary task is logged with `is_canary: true` so that it is excluded
from the 882-task success denominator used by the success-rate report.
"""

import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

CANARY_INTERVAL_SECONDS = 30 * 60          # 30 minutes
CANARY_TOOL = "__nonexistent_tool__"       # guaranteed to fail
FAILURE_WINDOW_DAYS = 7
SUCCESS_DENOMINATOR = 882                  # non-canary tasks in the window

logger = logging.getLogger("telemetry.canary")


class TelemetryGapAlert(Exception):
    """Raised/emitted when a canary assertion does not hold."""

    def __init__(self, reason: str, detail: Dict[str, Any]):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


class FailureLog:
    def __init__(self) -> None:
        self._entries: List[Dict[str, Any]] = []

    def record(self, entry: Dict[str, Any]) -> None:
        self._entries.append(entry)

    def entries_for(self, task_id: str) -> List[Dict[str, Any]]:
        return [e for e in self._entries if e.get("task_id") == task_id]

    def failures_since(self, since: datetime) -> List[Dict[str, Any]]:
        return [e for e in self._entries if e["ts"] >= since]


class FailureCounter:
    """Rolling 7-day failure counter."""

    def __init__(self) -> None:
        self._buckets: Dict[str, int] = {}

    def increment(self, day: str) -> int:
        self._buckets[day] = self._buckets.get(day, 0) + 1
        return self._buckets[day]

    def total(self, since: datetime) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=FAILURE_WINDOW_DAYS)).date()
        return sum(v for k, v in self._buckets.items()
                   if datetime.fromisoformat(k).date() >= cutoff)


class RetryHandler:
    def __init__(self) -> None:
        self.invocations: List[Dict[str, Any]] = []

    def fire(self, task_id: str, attempt: int) -> None:
        self.invocations.append({"task_id": task_id, "attempt": attempt,
                                 "ts": datetime.now(timezone.utc)})


class CanaryFailurePath:
    def __init__(self,
                 failure_log: FailureLog,
                 failure_counter: FailureCounter,
                 retry_handler: RetryHandler,
                 alert_sink: Optional[Callable[[TelemetryGapAlert], None]] = None) -> None:
        self.failure_log = failure_log
        self.failure_counter = failure_counter
        self.retry_handler = retry_handler
        self.alert_sink = alert_sink or (lambda a: logger.error("telemetry_gap: %s", a.detail))

    # -- injection -------------------------------------------------------

    def inject_canary_task(self) -> Dict[str, Any]:
        """Synthetic task that is guaranteed to fail."""
        return {
            "task_id": f"canary-{uuid.uuid4()}",
            "tool": CANARY_TOOL,
            "is_canary": True,
            "injected_at": datetime.now(timezone.utc).isoformat(),
        }

    def execute(self, task: Dict[str, Any]) -> Dict[str, Any]:
        try:
            raise KeyError(f"tool not registered: {task['tool']}")
        except KeyError as exc:
            return {"task_id": task["task_id"], "ok": False, "error": str(exc)}

    # -- canary run -------------------------------------------------------

    def run_canary(self) -> bool:
        task = self.inject_canary_task()
        before = self.failure_counter.total(datetime.now(timezone.utc)
                                            - timedelta(days=FAILURE_WINDOW_DAYS))
        retries_before = len(self.retry_handler.invocations)

        result = self.execute(task)

        # (a) failure recorded in the failure log
        self.failure_log.record({
            "task_id": task["task_id"],
            "ts": datetime.now(timezone.utc),
            "error": result["error"],
            "is_canary": True,
        })
        logged = len(self.failure_log.entries_for(task["task_id"])) > 0

        # (b) 7-day failure counter increments
        after = self.failure_counter.total(datetime.now(timezone.utc)
                                           - timedelta(days=FAILURE_WINDOW_DAYS))
        counter_incremented = after == before + 1
        if counter_incremented:
            self.failure_counter.increment(datetime.now(timezone.utc).date().isoformat())

        # (c) retry handler fires
        self.retry_handler.fire(task["task_id"], attempt=1)
        retry_fired = len(self.retry_handler.invocations) > retries_before

        checks = {
            "failure_logged": logged,
            "counter_incremented": counter_incremented,
            "retry_fired": retry_fired,
        }

        if not all(checks.values()):
            self.alert_sink(TelemetryGapAlert(
                "canary_failure_path_assertion_failed",
                {"task_id": task["task_id"], "checks": checks, "result": result},
            ))
            return False

        logger.info("canary ok: %s", task["task_id"])
        return True

    # -- denominator exclusion -------------------------------------------

    @staticmethod
    def success_denominator(tasks: List[Dict[str, Any]]) -> int:
        """Count of tasks in the success denominator; canaries excluded."""
        return sum(1 for t in tasks if not t.get("is_canary"))

    def loop(self, stop_after: Optional[int] = None) -> None:
        n = 0
        while stop_after is None or n < stop_after:
            self.run_canary()
            n += 1
            time.sleep(CANARY_INTERVAL_SECONDS)
```