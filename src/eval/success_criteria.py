```python
"""Post-condition validator for task runs.

The raw success rate (100% over 708 tasks, zero failures) is not trustworthy on
its own: the success detector is lenient, so a task can report `success` while
the work it promised never actually landed. This module runs *after* each task
and asserts the expected artifacts are really there:

  * the declared output file exists and is non-empty (when a file was expected)
  * the HTTP response, if any, carried a 2xx status
  * captured output is non-empty (when output was expected)
  * the process exit code was 0

When a task returned success but a post-condition is unmet, the task is flagged
`soft_failure` with a machine-readable reason code. Soft failures are appended
to `metrics/soft_failures.jsonl` and rolled up into a `verified_success_rate`
metric that is reported separately from the raw success rate.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

SOFT_FAILURES_PATH = os.path.join("metrics", "soft_failures.jsonl")

# Reason codes. One per unmet post-condition; a task may carry several.
REASON_FILE_MISSING = "artifact_file_missing"
REASON_FILE_EMPTY = "artifact_file_empty"
REASON_HTTP_NON_2XX = "http_status_not_2xx"
REASON_OUTPUT_EMPTY = "output_empty"
REASON_NONZERO_EXIT = "exit_code_nonzero"

EXIT_CODE_OK = 0
HTTP_SUCCESS_MIN = 200
HTTP_SUCCESS_MAX = 299


@dataclass
class PostConditionResult:
    """Outcome of validating one task's post-conditions."""

    task_id: str
    success: bool
    soft_failure: bool = False
    reason_codes: list[str] = field(default_factory=list)
    checks: dict[str, bool] = field(default_factory=dict)

    def as_record(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "raw_success": self.success,
            "soft_failure": self.soft_failure,
            "reason_codes": self.reason_codes,
            "checks": self.checks,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }


def validate_post_conditions(task: Mapping[str, Any]) -> PostConditionResult:
    """Assert the expected artifacts of a completed task actually exist."""
    task_id = str(task.get("task_id", ""))
    raw_success = bool(task.get("success", False))

    checks: dict[str, bool] = {}
    reasons: list[str] = []

    # 1. Expected file artifact: present and non-empty.
    expected_file = task.get("expected_artifact")
    if expected_file:
        exists = os.path.isfile(expected_file)
        checks["file_exists"] = exists
        if not exists:
            reasons.append(REASON_FILE_MISSING)
        else:
            non_empty = os.path.getsize(expected_file) > 0
            checks["file_non_empty"] = non_empty
            if not non_empty:
                reasons.append(REASON_FILE_EMPTY)

    # 2. HTTP status, when the task made a request.
    if "http_status" in task and task["http_status"] is not None:
        status = int(task["http_status"])
        ok = HTTP_SUCCESS_MIN <= status <= HTTP_SUCCESS_MAX
        checks["http_2xx"] = ok
        if not ok:
            reasons.append(REASON_HTTP_NON_2XX)

    # 3. Non-empty captured output, when output was expected.
    if task.get("expect_output"):
        output = task.get("output") or ""
        non_empty = bool(str(output).strip())
        checks["output_non_empty"] = non_empty
        if not non_empty:
            reasons.append(REASON_OUTPUT_EMPTY)

    # 4. Exit code 0, when the task ran a process.
    if "exit_code" in task and task["exit_code"] is not None:
        code = int(task["exit_code"])
        ok = code == EXIT_CODE_OK
        checks["exit_code_zero"] = ok
        if not ok:
            reasons.append(REASON_NONZERO_EXIT)

    # A soft failure is only meaningful for tasks that claimed success.
    soft_failure = raw_success and bool(reasons)

    return PostConditionResult(
        task_id=task_id,
        success=raw_success,
        soft_failure=soft_failure,
        reason_codes=reasons,
        checks=checks,
    )


def append_soft_failures(records: Iterable[PostConditionResult],
                        path: str = SOFT_FAILURES_PATH) -> int:
    """Append soft-failure records to the JSONL sink. Returns count written."""
    soft = [r for r in records if r.soft_failure]
    if not soft:
        return 0
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for record in soft:
            fh.write(json.dumps(record.as_record(), sort_keys=True) + "\n")
    return len(soft)


def verified_success_rate(results: Iterable[PostConditionResult]) -> float:
    """Share of tasks that both reported success and passed post-conditions."""
    results = list(results)
    total = len(results)
    if total == 0:
        return 0.0
    verified = sum(
        1 for r in results if r.success and not r.soft_failure
    )
    return verified / total


def raw_success_rate(results: Iterable[PostConditionResult]) -> float:
    """Share of tasks that reported success, ignoring post-conditions."""
    results = list(results)
    total = len(results)
    if total == 0:
        return 0.0
    return sum(1 for r in results if r.success) / total


def summarize(results: Iterable[PostConditionResult],
              path: str = SOFT_FAILURES_PATH) -> dict[str, Any]:
    """Validate, persist soft failures, and emit both rate metrics."""
    results = list(results)
    written = append_soft_failures(results, path)
    return {
        "tasks": len(results),
        "raw_success_rate": raw_success_rate(results),
        "verified_success_rate": verified_success_rate(results),
        "soft_failures": written,
        "soft_failure_path": path,
    }
```