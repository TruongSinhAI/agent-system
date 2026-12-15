```python
"""Task runner with post-execution verification hooks.

Every task is followed by a verification step that runs *after* the task
body completes and *before* the success flag is written to the ledger.

A registry maps ``task_type -> assertion callable``.  Each assertion
receives the finished :class:`TaskResult` and returns ``True``/``False``
(or raises, which is treated as ``False``).  If no assertion is
registered for a task's type, the task is recorded with
``verified: None`` and a warning is logged.

Success-rate reporting distinguishes two numbers:

* ``reported_success`` -- tasks whose body did not raise.
* ``verified_success`` -- tasks whose body did not raise *and* whose
  assertion returned ``True``.

``verified: False`` counts as a failure in the 7-day failure list.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

SEVEN_DAYS = timedelta(days=7)


# --------------------------------------------------------------------------
# Result container
# --------------------------------------------------------------------------
@dataclass
class TaskResult:
    task_id: str
    task_type: str
    started_at: datetime
    finished_at: datetime
    reported_success: bool
    verified: Optional[bool] = None
    verify_detail: str = ""
    exit_code: Optional[int] = None
    output_path: Optional[str] = None
    http_status: Optional[int] = None
    json_payload: Optional[object] = None
    row_count: Optional[int] = None
    error: Optional[str] = None
    meta: Dict[str, object] = field(default_factory=dict)


# --------------------------------------------------------------------------
# Assertions
# --------------------------------------------------------------------------
def assert_output_file(result: TaskResult) -> bool:
    """Output file exists and is non-empty."""
    path = result.output_path
    if not path:
        return False
    if not os.path.exists(path):
        result.verify_detail = f"missing output file: {path}"
        return False
    if os.path.getsize(path) == 0:
        result.verify_detail = f"empty output file: {path}"
        return False
    result.verify_detail = "output file present and non-empty"
    return True


def assert_http_status(result: TaskResult) -> bool:
    """HTTP status < 400."""
    status = result.http_status
    if status is None:
        result.verify_detail = "no HTTP status recorded"
        return False
    ok = status < 400
    result.verify_detail = f"http status {status}"
    return ok


def assert_json_parses(result: TaskResult) -> bool:
    """JSON parses."""
    payload = result.json_payload
    if isinstance(payload, str):
        try:
            json.loads(payload)
        except (ValueError, TypeError) as exc:
            result.verify_detail = f"json parse error: {exc}"
            return False
    elif payload is None:
        result.verify_detail = "no json payload recorded"
        return False
    result.verify_detail = "json parses"
    return True


def assert_row_count(result: TaskResult) -> bool:
    """Row count > 0."""
    count = result.row_count
    if count is None:
        result.verify_detail = "no row count recorded"
        return False
    ok = count > 0
    result.verify_detail = f"row count {count}"
    return ok


def assert_exit_code_zero(result: TaskResult) -> bool:
    """Exit code 0."""
    code = result.exit_code
    if code is None:
        result.verify_detail = "no exit code recorded"
        return False
    ok = code == 0
    result.verify_detail = f"exit code {code}"
    return ok


#: task_type -> assertion callable
VERIFICATION_REGISTRY: Dict[str, Callable[[TaskResult], bool]] = {
    "file_export": assert_output_file,
    "http_fetch": assert_http_status,
    "api_call": assert_http_status,
    "json_parse": assert_json_parses,
    "etl_load": assert_row_count,
    "db_load": assert_row_count,
    "shell": assert_exit_code_zero,
    "process": assert_exit_code_zero,
}


def register_assertion(task_type: str, assertion: Callable[[TaskResult], bool]) -> None:
    """Register (or replace) the assertion for a task type."""
    VERIFICATION_REGISTRY[task_type] = assertion


# --------------------------------------------------------------------------
# Verification hook
# --------------------------------------------------------------------------
def run_verification(result: TaskResult) -> TaskResult:
    """Post-execution hook: runs after every task, before success is written."""
    assertion = VERIFICATION_REGISTRY.get(result.task_type)
    if assertion is None:
        result.verified = None
        result.verify_detail = "no assertion registered"
        logger.warning(
            "no verification assertion registered for task_type=%r (task_id=%s); "
            "recording verified=null",
            result.task_type,
            result.task_id,
        )
        return result

    try:
        result.verified = bool(assertion(result))
    except Exception as exc:  # assertion blew up -> treat as failure
        result.verified = False
        result.verify_detail = f"assertion raised: {exc!r}"
        logger.warning(
            "verification assertion raised for task_id=%s: %r",
            result.task_id,
            exc,
        )
    return result


# --------------------------------------------------------------------------
# Success-rate computation
# --------------------------------------------------------------------------
def compute_success_rates(results: List[TaskResult]) -> Dict[str, object]:
    """Report ``reported_success`` and ``verified_success`` separately."""
    total = len(results)
    if total == 0:
        return {
            "total": 0,
            "reported_success": 0,
            "reported_success_rate": 0.0,
            "verified_success": 0,
            "verified_success_rate": 0.0,
            "unverified": 0,
        }

    reported = sum(1 for r in results if r.reported_success)
    verified = sum(1 for r in results if r.verified is True)
    unverified = sum(1 for r in results if r.verified is None)

    return {
        "total": total,
        "reported_success": reported,
        "reported_success_rate": reported / total,
        "verified_success": verified,
        "verified_success_rate": verified / total,
        "unverified": unverified,
    }


def failure_list_7d(results: List[TaskResult], now: Optional[datetime] = None) -> List[TaskResult]:
    """7-day failure list; ``verified: False`` counts as a failure."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - SEVEN_DAYS

    failures: List[TaskResult] = []
    for r in results:
        if r.finished_at < cutoff:
            continue
        if not r.reported_success or r.verified is False:
            failures.append(r)
    return failures


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------
def execute(task_id: str, task_type: str, body: Callable[[], TaskResult]) -> TaskResult:
    """Run a task, verify it, then write the success flag."""
    started = datetime.now(timezone.utc)
    try:
        result = body()
        result.reported_success = True
    except Exception as exc:
        result = TaskResult(
            task_id=task_id,
            task_type=task_type,
            started_at=started,
            finished_at=datetime.now(timezone.utc),
            reported_success=False,
            error=repr(exc),
        )
    result.finished_at = datetime.now(timezone.utc)

    # verification hook: after execution, before the success flag is written
    run_verification(result)

    result.meta["success_flag"] = result.reported_success and result.verified is not False
    return result
```