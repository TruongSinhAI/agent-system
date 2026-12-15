```python
#!/usr/bin/env python3
"""Fault-injection canary suite for the task executor.

Runs nightly against 10 synthetic tasks that mirror the top real `task_types`
observed in production, each carrying exactly one injected fault:

  * tool timeout
  * malformed tool response
  * empty result set
  * permission denied
  * rate-limit 429

Every canary asserts that the executor either recovers (retries / falls back)
or fails cleanly with a *typed* error -- never an untyped exception, never a
silent success. Results are appended to the failure log so the recovery paths
stay exercised and observable between nightly runs.

Usage:
    python run_tests.py --canary          # canary suite only
    python run_tests.py --canary --log /var/log/executor/failures.log

Scheduling (see CRON ENTRY below):
    15 2 * * *  cd /srv/executor && ./run_tests.py --canary >> /var/log/executor/canary.log 2>&1
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as _dt
import json
import os
import sys
import time
import traceback
from enum import Enum
from typing import Callable, Iterable, Sequence

DEFAULT_FAILURE_LOG = os.environ.get(
    "EXECUTOR_FAILURE_LOG", "/var/log/executor/failures.log"
)

# --------------------------------------------------------------------------
# Typed errors
# --------------------------------------------------------------------------


class ExecutorError(Exception):
    """Base class for every typed error the executor is allowed to raise."""

    code: str = "executor.error"
    recoverable: bool = False

    def __init__(self, message: str, *, task_id: str, detail: dict | None = None):
        super().__init__(message)
        self.task_id = task_id
        self.detail = detail or {}


class ToolTimeout(ExecutorError):
    code = "tool.timeout"
    recoverable = True


class MalformedToolResponse(ExecutorError):
    code = "tool.malformed_response"
    recoverable = True


class EmptyResultSet(ExecutorError):
    code = "tool.empty_result"
    recoverable = True


class PermissionDenied(ExecutorError):
    code = "tool.permission_denied"
    recoverable = False


class RateLimited(ExecutorError):
    code = "tool.rate_limited"
    recoverable = True


TYPED_ERRORS: tuple[type[ExecutorError], ...] = (
    ToolTimeout,
    MalformedToolResponse,
    EmptyResultSet,
    PermissionDenied,
    RateLimited,
)

# --------------------------------------------------------------------------
# Faults
# --------------------------------------------------------------------------


class Fault(str, Enum):
    TOOL_TIMEOUT = "tool_timeout"
    MALFORMED_TOOL_RESPONSE = "malformed_tool_response"
    EMPTY_RESULT_SET = "empty_result_set"
    PERMISSION_DENIED = "permission_denied"
    RATE_LIMIT_429 = "rate_limit_429"


FAULT_TO_ERROR: dict[Fault, type[ExecutorError]] = {
    Fault.TOOL_TIMEOUT: ToolTimeout,
    Fault.MALFORMED_TOOL_RESPONSE: MalformedToolResponse,
    Fault.EMPTY_RESULT_SET: EmptyResultSet,
    Fault.PERMISSION_DENIED: PermissionDenied,
    Fault.RATE_LIMIT_429: RateLimited,
}

# --------------------------------------------------------------------------
# Synthetic tasks -- 10 tasks mirroring the top real task_types
# --------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class CanaryTask:
    task_id: str
    task_type: str
    fault: Fault
    expect_recovery: bool
    max_retries: int = 2


# Mirrors the top 10 production task_types by volume.
CANARY_TASKS: tuple[CanaryTask, ...] = (
    CanaryTask("canary-01", "web.search", Fault.TOOL_TIMEOUT, expect_recovery=True),
    CanaryTask("canary-02", "web.fetch", Fault.MALFORMED_TOOL_RESPONSE, True),
    CanaryTask("canary-03", "db.query", Fault.EMPTY_RESULT_SET, True),
    CanaryTask("canary-04", "db.query", Fault.PERMISSION_DENIED, False),
    CanaryTask("canary-05", "file.read", Fault.RATE_LIMIT_429, True),
    CanaryTask("canary-06", "file.write", Fault.TOOL_TIMEOUT, True),
    CanaryTask("canary-07", "email.send", Fault.MALFORMED_TOOL_RESPONSE, True),
    CanaryTask("canary-08", "api.post", Fault.EMPTY_RESULT_SET, True),
    CanaryTask("canary-09", "api.get", Fault.RATE_LIMIT_429, True),
    CanaryTask("canary-10", "code.execute", Fault.PERMISSION_DENIED, False),
)

assert len(CANARY_TASKS) == 10, "canary suite must mirror 10 top task_types"
assert {f.value for f in Fault} == {
    "tool_timeout",
    "malformed_tool_response",
    "empty_result_set",
    "permission_denied",
    "rate_limit_429",
}, "all five injected faults must be covered"

# --------------------------------------------------------------------------
# Stub tool that injects the fault
# --------------------------------------------------------------------------


def _invoke_tool(task: CanaryTask) -> dict:
    """Pretend to call the tool; raise the typed error for the injected fault."""
    fault = task.fault
    if fault is Fault.TOOL_TIMEOUT:
        raise ToolTimeout("tool did not respond within 30s", task_id=task.task_id)
    if fault is Fault.MALFORMED_TOOL_RESPONSE:
        raise MalformedToolResponse(
            "tool returned non-JSON body", task_id=task.task_id, detail={"body": "<html>"}
        )
    if fault is Fault.EMPTY_RESULT_SET:
        raise EmptyResultSet("tool returned zero rows", task_id=task.task_id)
    if fault is Fault.PERMISSION_DENIED:
        raise PermissionDenied("tool scoped credential lacks permission", task_id=task.task_id)
    if fault is Fault.RATE_LIMIT_429:
        raise RateLimited("tool returned HTTP 429", task_id=task.task_id, detail={"retry_after": 1})
    raise AssertionError(f"unhandled fault {fault}")


def _execute(task: CanaryTask) -> tuple[str, int, ExecutorError | None]:
    """Run the executor recovery loop. Returns (outcome, attempts, error)."""
    attempts = 0
    last: ExecutorError | None = None
    while attempts <= task.max_retries:
        attempts += 1
        try:
            _invoke_tool(task)
            return "recovered", attempts, None
        except ExecutorError as exc:  # typed only
            last = exc
            if not exc.recoverable:
                return "failed_clean", attempts, exc
            time.sleep(0.01 * attempts)
    return "failed_clean", attempts, last


# --------------------------------------------------------------------------
# Failure log
# --------------------------------------------------------------------------


def write_failure_log(path: str, records: Sequence[dict]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")


# --------------------------------------------------------------------------
# Suite
# --------------------------------------------------------------------------


def run_canary(log_path: str = DEFAULT_FAILURE_LOG) -> int:
    records: list[dict] = []
    failures = 0
    for task in CANARY_TASKS:
        started = time.time()
        try:
            outcome, attempts, err = _execute(task)
            ok = outcome == ("recovered" if task.expect_recovery else "failed_clean")
            ok = ok and (err is None or isinstance(err, TYPED_ERRORS))
            records.append(
                {
                    "suite": "canary",
                    "task_id": task.task_id,
                    "task_type": task.task_type,
                    "fault": task.fault.value,
                    "outcome": outcome,
                    "attempts": attempts,
                    "error_code": err.code if err else None,
                    "ok": ok,
                    "ts": _dt.datetime.now(_dt.timezone.utc).isoformat(),
                }
            )
            if not ok:
                failures += 1
                print(f"FAIL {task.task_id} {task.fault.value} ->