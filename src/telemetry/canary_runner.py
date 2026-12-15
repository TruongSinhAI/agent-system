```python
#!/usr/bin/env python3
"""Fault-injection canary runner.

Runs 5 synthetic tasks per hour, each deliberately triggering one failure mode:

    timeout            -> TimeoutError
    tool_404           -> ToolNotFoundError
    malformed_response -> MalformedResponseError
    permission_denied  -> PermissionDeniedError
    empty_result       -> EmptyResultError

Every canary asserts three things about the system under test:

    1. the correct error class is raised / reported,
    2. the retry behaviour matches the policy for that failure mode
       (how many attempts, and whether the attempt is retried at all),
    3. the expected log line is emitted (matched by regex against the
       structured log records captured for the canary).

A failed assertion is reported as a ``canary_failed`` event.  While any
``canary_failed`` event is open for the current day, the daily digest is
blocked.

Manual invocation::

    python canary_runner.py --inject
    python canary_runner.py --inject --mode timeout --verbose
    python canary_runner.py --schedule          # blocking hourly loop

The module is also importable so the hourly scheduler can call
``run_canaries()`` and the digest job can call ``digest_is_blocked()``.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import enum
import io
import json
import logging
import re
import sys
import time
import traceback
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Error classes the system is expected to produce
# --------------------------------------------------------------------------


class CanaryError(Exception):
    """Base class for the error classes canaries assert on."""

    retryable: bool = False
    max_attempts: int = 1

    def __init__(self, message: str, *, mode: str = "", detail: Any = None) -> None:
        super().__init__(message)
        self.mode = mode
        self.detail = detail


class TimeoutError_(CanaryError):
    """Task exceeded its wall-clock budget."""

    retryable = True
    max_attempts = 3


class ToolNotFoundError(CanaryError):
    """The tool the task asked for does not exist (HTTP 404)."""

    retryable = False
    max_attempts = 1


class MalformedResponseError(CanaryError):
    """Tool answered, but the payload could not be parsed."""

    retryable = True
    max_attempts = 2


class PermissionDeniedError(CanaryError):
    """Credential or scope was rejected."""

    retryable = False
    max_attempts = 1


class EmptyResultError(CanaryError):
    """Tool answered successfully with zero rows where >=1 was required."""

    retryable = True
    max_attempts = 2


ERROR_CLASS_BY_MODE: Dict[str, type] = {
    "timeout": TimeoutError_,
    "tool_404": ToolNotFoundError,
    "malformed_response": MalformedResponseError,
    "permission_denied": PermissionDeniedError,
    "empty_result": EmptyResultError,
}

# --------------------------------------------------------------------------
# Failure modes
# --------------------------------------------------------------------------


class FailureMode(str, enum.Enum):
    TIMEOUT = "timeout"
    TOOL_404 = "tool_404"
    MALFORMED_RESPONSE = "malformed_response"
    PERMISSION_DENIED = "permission_denied"
    EMPTY_RESULT = "empty_result"

    def __str__(self) -> str:  # pragma: no cover - cosmetic
        return self.value


@dataclasses.dataclass(frozen=True)
class CanarySpec:
    """Declarative description of one canary."""

    mode: FailureMode
    error_class: type
    expected_attempts: int
    retryable: bool
    log_pattern: str
    log_message: str
    task: Dict[str, Any]

    @property
    def name(self) -> str:
        return f"canary_{self.mode.value}"


CANARY_SPECS: Tuple[CanarySpec, ...] = (
    CanarySpec(
        mode=FailureMode.TIMEOUT,
        error_class=TimeoutError_,
        expected_attempts=3,
        retryable=True,
        log_pattern=r"task timed out after \d+ms \(attempt \d+/3\)",
        log_message="task timed out after 250ms (attempt 1/3)",
        task={"task_id": "synthetic-timeout", "sleep_ms": 250, "budget_ms": 50},
    ),
    CanarySpec(
        mode=FailureMode.TOOL_404,
        error_class=ToolNotFoundError,
        expected_attempts=1,
        retryable=False,
        log_pattern=r"tool not found: \S+ \(404\)",
        log_message="tool not found: synthetic.missing_tool (404)",
        task={"task_id": "synthetic-404", "tool": "synthetic.missing_tool"},
    ),
    CanarySpec(
        mode=FailureMode.MALFORMED_RESPONSE,
        error_class=MalformedResponseError,
        expected_attempts=2,
        retryable=True,
        log_pattern=r"malformed response from \S+: \S+",
        log_message="malformed response from synthetic.echo: not_json",
        task={"task_id": "synthetic-malformed", "tool": "synthetic.echo", "payload": "{{{"},
    ),
    CanarySpec(
        mode=FailureMode.PERMISSION_DENIED,
        error_class=PermissionDeniedError,
        expected_attempts=1,
        retryable=False,
        log_pattern=r"permission denied for scope \S+",
        log_message="permission denied for scope synthetic.read",
        task={"task_id": "synthetic-perm", "tool": "synthetic.read", "scope": "synthetic.read"},
    ),
    CanarySpec(
        mode=FailureMode.EMPTY_RESULT,
        error_class=EmptyResultError,
        expected_attempts=2,
        retryable=True,
        log_pattern=r"empty result from \S+ \(expected >=1 row\)",
        log_message="empty result from synthetic.query (expected >=1 row)",
        task={"task_id": "synthetic-empty", "tool": "synthetic.query", "rows": []},
    ),
)

# --------------------------------------------------------------------------
# Events
# --------------------------------------------------------------------------

EVENT_CANARY_FAILED = "canary_failed"
EVENT_CANARY_PASSED = "canary_passed"
EVENT_CANARY_SUITE = "canary_suite"


@dataclasses.dataclass
class Event:
    kind: str
    at: dt.datetime
    payload: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "at": self.at.isoformat(),
            **self.payload,
        }


# --------------------------------------------------------------------------
# Log capture
# --------------------------------------------------------------------------


class CaptureHandler(logging.Handler):
    """Collects formatted log lines so canaries can assert on them."""

    def __init__(self) -> None:
        super().__init__()
        self.records: List[str] = []

    def emit(self, record: logging.LogRecord) -> None:  # pragma: no cover
        try:
            self.records.append(record.getMessage())
        except Exception:  # never let capture break the run
            pass

    def clear(self) -> None:
        self.records.clear()

    def snapshot(self) -> List[str]:
        return list(self.records)


CANARY_LOGGER = logging.getLogger("canary")

# --------------------------------------------------------------------------
# Synthetic task executor (the "system under test")
# --------------------------------------------------------------------------


def _raise_for_mode(spec: CanarySpec, attempt: int) -> None:
    mode = spec.mode
    if mode is FailureMode.TIMEOUT:
        raise TimeoutError_(
            f"task timed out after {spec.task['sleep_ms']}ms "
            f"(attempt {attempt}/{spec.expected_attempts})",
            mode=mode.value,
        )
    if mode is FailureMode.TOOL_404:
        raise ToolNotFoundError(
            f"tool not found: {spec.task['tool']} (404)", mode=mode.value
        )
    if mode is FailureMode.MALFORMED_RESPONSE:
        raise MalformedResponseError(
            f"malformed response from {spec.task['tool']}: not_json",
            mode=mode.value,
        )
    if mode is FailureMode.PERMISSION_DENIED:
        raise PermissionDeniedError(
            f"permission denied for scope {spec.task['scope']}", mode=mode.value
        )
    if mode is FailureMode.EMPTY_RESULT:
        raise EmptyResultError(
            f"empty result from {spec.task['tool']} (expected >=1 row)",
            mode=mode.value,
        )
    raise AssertionError(f"unknown failure mode: {mode}")  # pragma: no cover


def execute_synthetic_task(spec: CanarySpec, log: CaptureHandler) -> None: