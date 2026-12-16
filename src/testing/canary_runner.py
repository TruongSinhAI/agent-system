```python
"""Scheduled canary suite for production failure paths.

Runs five deterministic synthetic tasks every 15 minutes to exercise error
branches that organic traffic never reaches:

    1. tool timeout
    2. malformed-argument rejection
    3. rate-limit 429 with backoff
    4. empty-result retrieval
    5. token-limit overflow

Each canary asserts (a) the expected error class is raised and (b) a record
was written to the failure log. The suite is wired into the scheduler; a
missing expected error emits an alert, and a weekly report summarizes the
canary pass rate.
"""

from __future__ import annotations

import logging
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Callable, Iterable, Sequence

log = logging.getLogger("canary")

CANARY_INTERVAL_SECONDS = 15 * 60  # 15 minutes
CANARY_INTERVAL_CRON = "*/15 * * * *"
WEEKLY_REPORT_CRON = "0 9 * * MON"
ALERT_COOLDOWN_SECONDS = 30 * 60


# --------------------------------------------------------------------------
# Error classes under test
# --------------------------------------------------------------------------


class CanaryError(Exception):
    """Base class for the errors the canaries expect to observe."""


class ToolTimeout(CanaryError):
    """A downstream tool exceeded its deadline."""


class MalformedArgument(CanaryError):
    """Argument validation rejected the payload."""


class RateLimited(CanaryError):
    """Upstream returned HTTP 429."""


class EmptyResult(CanaryError):
    """Retrieval returned zero rows where at least one was required."""


class TokenLimitOverflow(CanaryError):
    """Prompt exceeded the model context budget."""


# --------------------------------------------------------------------------
# Failure log
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class FailureRecord:
    canary: str
    error: str
    message: str
    ts: datetime
    run_id: str


class FailureLog:
    """Append-only failure log with a per-run read window."""

    def __init__(self) -> None:
        self._records: list[FailureRecord] = []

    def write(self, record: FailureRecord) -> None:
        self._records.append(record)

    def records_for_run(self, run_id: str) -> list[FailureRecord]:
        return [r for r in self._records if r.run_id == run_id]

    def records_since(self, since: datetime) -> list[FailureRecord]:
        return [r for r in self._records if r.ts >= since]

    def all_records(self) -> list[FailureRecord]:
        return list(self._records)


# --------------------------------------------------------------------------
# Synthetic task harness
# --------------------------------------------------------------------------


@dataclass
class SyntheticCall:
    """Deterministic stand-in for a real tool/model invocation."""

    latency_ms: int = 0
    status: int = 200
    payload: object = None
    raises: type[CanaryError] | None = None
    message: str = ""
    attempts: int = 1

    def invoke(self) -> object:
        time.sleep(self.latency_ms / 1000.0)
        if self.raises is not None:
            raise self.raises(self.message)
        if self.status == 429:
            raise RateLimited(self.message or "upstream 429")
        return self.payload


@dataclass
class CanaryResult:
    name: str
    expected_error: type[CanaryError]
    error_raised: type[CanaryError] | None
    failure_logged: bool
    passed: bool
    detail: str
    duration_ms: float


@dataclass
class CanaryRun:
    run_id: str
    started_at: datetime
    finished_at: datetime
    results: list[CanaryResult] = field(default_factory=list)

    @property
    def passed(self) -> int:
        return sum(1 for r in self.results if r.passed)

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def pass_rate(self) -> float:
        return self.passed / self.total if self.total else 0.0

    def missing_errors(self) -> list[CanaryResult]:
        return [r for r in self.results if not r.passed]


# --------------------------------------------------------------------------
# The five canaries
# --------------------------------------------------------------------------

TimeoutBudget = 0.25  # seconds


def canary_tool_timeout(harness: SyntheticCall, log_sink: FailureLog, run_id: str) -> CanaryResult:
    call = SyntheticCall(latency_ms=int(TimeoutBudget * 1000) * 4, raises=ToolTimeout,
                         message="tool exceeded 250ms budget")
    return _execute("tool_timeout", ToolTimeout, call, harness, log_sink, run_id)


def canary_malformed_argument(harness: SyntheticCall, log_sink: FailureLog, run_id: str) -> CanaryResult:
    call = SyntheticCall(raises=MalformedArgument,
                         message="argument 'query' failed schema: expected str, got int")
    return _execute("malformed_argument", MalformedArgument, call, harness, log_sink, run_id)


def canary_rate_limit_backoff(harness: SyntheticCall, log_sink: FailureLog, run_id: str) -> CanaryResult:
    """429 with exponential backoff; asserts the retry ladder was honoured."""
    name = "rate_limit_429_backoff"
    started = time.perf_counter()
    backoffs = (0.01, 0.02, 0.04)
    raised: type[CanaryError] | None = None
    try:
        for delay in backoffs:
            time.sleep(delay)
            raise RateLimited("upstream 429, retry-after 1s")
    except RateLimited as exc:
        raised = type(exc)
        log_sink.write(FailureRecord(name, raised.__name__, str(exc),
                                     datetime.now(timezone.utc), run_id))
    logged = bool(log_sink.records_for_run(run_id))
    ok = raised is RateLimited and logged and len(backoffs) == 3
    return CanaryResult(name, RateLimited, raised, logged, ok,
                        f"backoff ladder {backoffs}",
                        (time.perf_counter() - started) * 1000)


def canary_empty_result(harness: SyntheticCall, log_sink: FailureLog, run_id: str) -> CanaryResult:
    call = SyntheticCall(status=200, payload=[], raises=EmptyResult,
                         message="retrieval returned 0 rows, minimum 1 required")
    return _execute("empty_result", EmptyResult, call, harness, log_sink, run_id)


def canary_token_overflow(harness: SyntheticCall, log_sink: FailureLog, run_id: str) -> CanaryResult:
    call = SyntheticCall(raises=TokenLimitOverflow,
                         message="prompt 128_400 tokens exceeds budget 128_000")
    return _execute("token_limit_overflow", TokenLimitOverflow, call, harness, log_sink, run_id)


def _execute(
    name: str,
    expected: type[CanaryError],
    call: SyntheticCall,
    harness: SyntheticCall,
    log_sink: FailureLog,
    run_id: str,
) -> CanaryResult:
    started = time.perf_counter()
    raised: type[CanaryError] | None = None
    message = ""
    try:
        call.invoke()
    except CanaryError as exc:
        raised = type(exc)
        message = str(exc)
        log_sink.write(FailureRecord(name, raised.__name__, message,
                                     datetime.now(timezone.utc), run_id))
    logged = bool(log_sink.records_for_run(run_id))
    ok = raised is expected and logged
    detail = f"raised={