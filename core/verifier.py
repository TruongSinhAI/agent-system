"""Task runner with an output verification layer.

Every task execution is verified before success is recorded. A task counts as
successful only if it is *verified*; unverified completions are tracked in a
separate `unconfirmed` counter and surfaced in the daily report.

Verification runs three checks after every task:

  1. schema check        -- output parses/validates against the task's declared
                            `output_schema`
  2. non-trivial check   -- rejects outputs below a per-task-type length or
                            token floor
  3. assertion check     -- runs any task-declared post-conditions (file
                            exists, HTTP 200, row count > 0)

`VerificationLayer.verify` returns ``{verified: bool, score: 0-1, reason: str}``
and the runner maps the result onto a task status of
``{success, success_unverified, failed}``. Metrics gain a ``verified_rate``
counter alongside the existing success counters, and `backfill_unverified`
re-verifies the last 7 days of logs to report how many of the 1185 recorded
"successes" were in fact unverified.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple


# ---------------------------------------------------------------------------
# Task status vocabulary
# ---------------------------------------------------------------------------

STATUS_SUCCESS = "success"
STATUS_SUCCESS_UNVERIFIED = "success_unverified"
STATUS_FAILED = "failed"

TASK_STATUSES: Tuple[str, ...] = (
    STATUS_SUCCESS,
    STATUS_SUCCESS_UNVERIFIED,
    STATUS_FAILED,
)

# The number of "successes" recorded in the historical log before the
# verification layer existed; used as the denominator when backfilling.
HISTORICAL_SUCCESSES = 1185
BACKFILL_WINDOW_DAYS = 7


# ---------------------------------------------------------------------------
# Check primitives
# ---------------------------------------------------------------------------

CheckResult = Dict[str, Any]  # {"name": str, "passed": bool, "detail": str}


def check_exit_code(exit_code: Optional[int], expected: int = 0) -> CheckResult:
    passed = exit_code == expected
    return {
        "name": "exit_code",
        "passed": passed,
        "detail": f"exit_code={exit_code!r} expected={expected}",
    }


def check_non_empty_output(output: Any) -> CheckResult:
    if output is None:
        empty = True
    elif isinstance(output, (str, bytes, list, tuple, dict, set)):
        empty = len(output) == 0
    else:
        empty = False
    return {
        "name": "non_empty_output",
        "passed": not empty,
        "detail": "output is empty" if empty else "output is non-empty",
    }


def check_schema(output: Any, schema: Dict[str, Any]) -> CheckResult:
    """Validate a structured output against a minimal JSON-schema subset."""
    errors: List[str] = []
    if not isinstance(output, dict):
        errors.append("output is not an object")
    else:
        for key in schema.get("required", []):
            if key not in output:
                errors.append(f"missing required key: {key}")
        for key, expected in schema.get("types", {}).items():
            if key in output and not isinstance(output[key], expected):
                errors.append(f"{key}: expected {expected.__name__}")
    return {
        "name": "schema",
        "passed": not errors,
        "detail": "; ".join(errors) or "schema satisfied",
    }


def check_parse(output: Any, parser: Callable[[Any], Any]) -> CheckResult:
    """Confirm a structured output is parseable/decodable."""
    try:
        parser(output)
    except Exception as exc:  # noqa: BLE001 - any parse failure is a check failure
        return {"name": "parse", "passed": False, "detail": f"parse error: {exc}"}
    return {"name": "parse", "passed": True, "detail": "output parsed"}


def _measure(output: Any) -> int:
    """Size of an output used by the non-trivial floor check."""
    if output is None:
        return 0
    if isinstance(output, (str, bytes)):
        return len(output)
    if isinstance(output, (list, tuple, set, dict)):
        return len(output)
    return 1


def _count_tokens(output: Any) -> int:
    if output is None:
        return 0
    if isinstance(output, bytes):
        try:
            output = output.decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            return len(output)
    if isinstance(output, str):
        return len(re.findall(r"\S+", output))
    if isinstance(output, (list, tuple, set, dict)):
        return len(output)
    return 1


def check_non_trivial(
    output: Any,
    min_length: int = 0,
    min_tokens: int = 0,
) -> CheckResult:
    """Reject outputs below the per-task-type length or token floor."""
    size = _measure(output)
    tokens = _count_tokens(output)
    errors: List[str] = []
    if min_length and size < min_length:
        errors.append(f"length {size} < floor {min_length}")
    if min_tokens and tokens < min_tokens:
        errors.append(f"tokens {tokens} < floor {min_tokens}")
    if not min_length and not min_tokens and size == 0:
        errors.append("output is trivially empty")
    return {
        "name": "non_trivial",
        "passed": not errors,
        "detail": "; ".join(errors) or f"non-trivial (size={size}, tokens={tokens})",
    }


def check_assertion(
    outcome: "TaskOutcome",
    post_conditions: Sequence[Callable[[Any], bool]],
) -> CheckResult:
    """Run any task-declared post-conditions (file exists, HTTP 200, rows > 0)."""
    failures: List[str] = []
    for index, condition in enumerate(post_conditions):
        try:
            if not bool(condition(outcome.output)):
                failures.append(f"post-condition #{index} failed")
        except Exception as exc:  # noqa: BLE001
            failures.append(f"post-condition #{index} error: {exc}")
    return {
        "name": "assertion",
        "passed": not failures,
        "detail": "; ".join(failures) or "post