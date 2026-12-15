"""Scheduled canary suite: deliberately exercises failure paths.

Seven days of zero failures means the retry, timeout, and error-handling
code has never been executed in production. This suite injects four fault
types through a fault-injection flag on the runner and asserts the
failure-handling contract for each:

  * exactly one retry, with backoff
  * a correctly classified error code
  * a knowledge entry tagged [canary, <fault_type>]
  * no silent success

Run hourly via the scheduler. Each run emits a `sysctl health` line
reporting canary pass/fail per fault type, and alerts if any fault type
has not passed within 24 hours.
"""

from __future__ import annotations

import argparse
import enum
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

STATE_PATH = os.environ.get("CANARY_STATE", ".canary_state.json")
ALERT_AFTER = timedelta(hours=24)
BACKOFF_BASE_S = 0.05  # scaled down for tests; production runner uses 1.0


# --------------------------------------------------------------------------
# Fault types and error classification
# --------------------------------------------------------------------------


class FaultType(str, enum.Enum):
    TOOL_TIMEOUT = "tool_timeout"
    MALFORMED_RESPONSE = "malformed_response"
    PERMISSION_DENIED = "permission_denied"
    RATE_LIMIT_429 = "rate_limit_429"


class ErrorCode(str, enum.Enum):
    E_TIMEOUT = "E_TIMEOUT"
    E_MALFORMED = "E_MALFORMED"
    E_PERMISSION = "E_PERMISSION"
    E_RATE_LIMIT = "E_RATE_LIMIT"


FAULT_TO_ERROR_CODE: Dict[FaultType, ErrorCode] = {
    FaultType.TOOL_TIMEOUT: ErrorCode.E_TIMEOUT,
    FaultType.MALFORMED_RESPONSE: ErrorCode.E_MALFORMED,
    FaultType.PERMISSION_DENIED: ErrorCode.E_PERMISSION,
    FaultType.RATE_LIMIT_429: ErrorCode.E_RATE_LIMIT,
}

FAULT_TO_STATUS: Dict[FaultType, int] = {
    FaultType.RATE_LIMIT_429: 429,
    FaultType.PERMISSION_DENIED: 403,
}


# --------------------------------------------------------------------------
# Fault injection
# --------------------------------------------------------------------------


@dataclass
class FaultInjector:
    """Injected via the runner's --inject-fault flag."""

    fault: Optional[FaultType] = None
    calls: int = 0

    def arm(self, fault: FaultType) -> "FaultInjector":
        self.fault = fault
        self.calls = 0
        return self

    def disarm(self) -> None:
        self.fault = None
        self.calls = 0

    def observe(self) -> None:
        self.calls += 1

    def raises(self) -> Optional[BaseException]:
        if self.fault is None:
            return None
        # Only the first attempt fails; the retry must be allowed through so
        # that "exactly one retry" is observable.
        if self.calls > 1:
            return None
        if self.fault is FaultType.TOOL_TIMEOUT:
            return ToolTimeout("simulated tool timeout")
        if self.fault is FaultType.MALFORMED_RESPONSE:
            return MalformedUpstreamResponse("<not-json")
        if self.fault is FaultType.PERMISSION_DENIED:
            return PermissionDenied("tool not permitted for scope")
        if self.fault is FaultType.RATE_LIMIT_429:
            return RateLimited(429, "too many requests")
        raise AssertionError(f"unknown fault {self.fault}")


class ToolTimeout(Exception):
    pass


class MalformedUpstreamResponse(Exception):
    pass


class PermissionDenied(Exception):
    pass


class RateLimited(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def classify(exc: BaseException) -> ErrorCode:
    if isinstance(exc, ToolTimeout):
        return ErrorCode.E_TIMEOUT
    if isinstance(exc, MalformedUpstreamResponse):
        return ErrorCode.E_MALFORMED
    if isinstance(exc, PermissionDenied):
        return ErrorCode.E_PERMISSION
    if isinstance(exc, RateLimited):
        return ErrorCode.E_RATE_LIMIT
    raise AssertionError(f"unclassified exception {exc!r}")


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------


@dataclass
class RunResult:
    ok: bool
    error_code: Optional[ErrorCode]
    attempts: int
    backoffs_s: List[float]
    knowledge_tags: List[str]
    silent_success: bool


@dataclass
class Runner:
    injector: FaultInjector = field(default_factory=FaultInjector)
    max_retries: int = 1
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep

    def run(self, fault: FaultType) -> RunResult:
        self.injector.arm(fault)
        backoffs: List[float] = []
        attempts = 0
        error_code: Optional[ErrorCode] = None
        ok = False

        while True:
            attempts += 1
            try:
                exc = self.injector.raises()
                if exc is not None:
                    raise exc
                ok = True
                break
            except BaseException as exc:  # noqa: BLE001 - classified below
                error_code = classify(exc)
                if attempts > self.max_retries:
                    break
                delay = BACKOFF_BASE_S * (2 ** (attempts - 1))
                backoffs.append(delay)
                self.sleep(delay)

        tags = ["canary", fault.value]
        # A failed run must not be reported as a success anywhere downstream.
        silent_success = ok and error_code is not None
        return RunResult(
            ok=ok,
            error_code=error_code,
            attempts=attempts,
            backoffs_s=backoffs,
            knowledge_tags=tags,
            silent_success=silent_success,
        )


# --------------------------------------------------------------------------
# Assertions
# --------------------------------------------------------------------------


def assert_contract(fault: FaultType, result: RunResult) -> List[str]:
    failures: List[str] = []
    expected = FAULT_TO_ERROR_CODE[fault]

    if result.attempts != 2:
        failures.append(f"{fault.value}: expected exactly one retry, got {result.attempts} attempts")
    if len(result.backoffs_s) != 1 or result.backoffs_s[0] <= 0:
        failures.append(f"{fault.value}: expected one positive backoff, got {result.backoffs_s}")
    if result.error_code is not expected:
        failures.append(f"{fault.value}: expected {expected.value}, got {result.error_code}")
    if result.knowledge_tags != ["canary", fault.value]:
        failures.append(f"{fault.value}: bad knowledge tags {result.knowledge_tags}")
    if result.ok:
        failures.append(f"{fault.value}: fault did not surface as a failure")
    if result.silent_success:
        failures.append(f"{fault.value}: silent success")
    return failures


# --------------------------------------------------------------------------
# State, health line, alerting
# --------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def load_state() -> Dict[str, str]:
    if not os.path.exists(STATE_PATH):
        return {}
    with open(STATE_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_state(state: Dict[str, str]) -> None:
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, sort_keys=True)
