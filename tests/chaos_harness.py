#!/usr/bin/env python3
"""Synthetic-failure injection harness ("chaos").

Wraps real tool calls and forces a named failure condition, then asserts that
the system either recovers (retry / fallback / degradation) or fails cleanly
with an error that maps onto a known class in the failure taxonomy.

Usage
-----
    chaos run --rate 0.05 --scenarios timeout,tool_error,empty_response,schema_mismatch,rate_limit

Nightly
------
    chaos nightly            # run + write reports/chaos_latest.json
    chaos taxonomy           # print the failure taxonomy
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as _dt
import enum
import functools
import json
import os
import random
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

REPORT_DIR = Path(os.environ.get("CHAOS_REPORT_DIR", "reports"))
LATEST_REPORT = REPORT_DIR / "chaos_latest.json"
TAXONOMY_VERSION = "1.2.0"

# --------------------------------------------------------------------------
# Failure taxonomy
# --------------------------------------------------------------------------


class ErrorClass(str, enum.Enum):
    """Canonical error classes. Scenario names map onto these."""

    TRANSIENT_NETWORK = "transient_network"
    UPSTREAM_TIMEOUT = "upstream_timeout"
    TOOL_ERROR = "tool_error"
    EMPTY_RESPONSE = "empty_response"
    SCHEMA_MISMATCH = "schema_mismatch"
    RATE_LIMITED = "rate_limited"
    AUTH_FAILURE = "auth_failure"
    BUDGET_EXHAUSTED = "budget_exhausted"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class TaxonomyEntry:
    scenario: str
    error_class: ErrorClass
    retryable: bool
    expected_recovery: str
    description: str


TAXONOMY: tuple[TaxonomyEntry, ...] = (
    TaxonomyEntry(
        scenario="timeout",
        error_class=ErrorClass.UPSTREAM_TIMEOUT,
        retryable=True,
        expected_recovery="retry_then_succeed",
        description="Tool call exceeds its deadline; harness injects a hang.",
    ),
    TaxonomyEntry(
        scenario="tool_error",
        error_class=ErrorClass.TOOL_ERROR,
        retryable=True,
        expected_recovery="retry_then_succeed",
        description="Tool raises a non-transient exception on first invocation.",
    ),
    TaxonomyEntry(
        scenario="empty_response",
        error_class=ErrorClass.EMPTY_RESPONSE,
        retryable=True,
        expected_recovery="retry_then_succeed",
        description="Tool returns a well-typed but empty payload.",
    ),
    TaxonomyEntry(
        scenario="schema_mismatch",
        error_class=ErrorClass.SCHEMA_MISMATCH,
        retryable=False,
        expected_recovery="fail_clean",
        description="Tool returns a payload that violates the declared schema.",
    ),
    TaxonomyEntry(
        scenario="rate_limit",
        error_class=ErrorClass.RATE_LIMITED,
        retryable=True,
        expected_recovery="backoff_then_succeed",
        description="Tool reports 429 / quota exhaustion; harness forces backoff.",
    ),
)

TAXONOMY_BY_SCENARIO: dict[str, TaxonomyEntry] = {e.scenario: e for e in TAXONOMY}

# Reverse mapping so a real production failure can be classified onto a known
# scenario / error class.
EXCEPTION_CLASS_MAP: tuple[tuple[str, str], ...] = (
    ("TimeoutError", "timeout"),
    ("asyncio.TimeoutError", "timeout"),
    ("socket.timeout", "timeout"),
    ("ConnectionError", "timeout"),
    ("HTTPError", "tool_error"),
    ("ToolError", "tool_error"),
    ("SchemaError", "schema_mismatch"),
    ("ValidationError", "schema_mismatch"),
    ("RateLimitError", "rate_limit"),
    ("EmptyResponseError", "empty_response"),
)


def classify_real_failure(exc: BaseException) -> str:
    """Map a real exception onto a known scenario name in the taxonomy."""
    for name, scenario in EXCEPTION_CLASS_MAP:
        if type(exc).__name__ == name or isinstance(exc, getattr(sys.modules.get("__builtins__", object), name, ())):
            return scenario
    text = f"{type(exc).__module__}.{type(exc).__name__}: {exc}".lower()
    if "timeout" in text or "timed out" in text:
        return "timeout"
    if "429" in text or "rate limit" in text or "quota" in text:
        return "rate_limit"
    if "schema" in text or "validation" in text:
        return "schema_mismatch"
    if "empty" in text:
        return "empty_response"
    return "tool_error"


# --------------------------------------------------------------------------
# Injection
# --------------------------------------------------------------------------


class InjectedFailure(Exception):
    """Raised by a scenario wrapper to force a condition."""

    def __init__(self, scenario: str, detail: str = "") -> None:
        super().__init__(f"{scenario}: {detail}" if detail else scenario)
        self.scenario = scenario
        self.detail = detail


@dataclass
class InjectionPlan:
    scenario: str
    fire_on_call: int = 1          # 1-based call index at which to inject
    payload: Any = None


class Scenario:
    """Base class: wraps a real tool call and forces one condition."""

    scenario: str = ""

    def __init__(self, entry: TaxonomyEntry | None = None) -> None:
        self.entry = entry or TAXONOMY_BY_SCENARIO[self.scenario]

    def should_inject(self, call_index: int, plan: InjectionPlan | None) -> bool:
        if plan is None:
            return True
        return call_index == plan.fire_on_call

    def wrap(self, call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError

    def assert_recovery(self, result: Any, attempts: int) -> str:
        """Return the observed outcome: recovered | degraded | failed_clean."""
        if attempts > 1:
            return "recovered"
        return "failed_clean"


class TimeoutScenario(Scenario):
    scenario = "timeout"

    def __init__(self, hang_seconds: float = 0.05, deadline: float = 0.01) -> None:
        super().__init__()
        self.hang_seconds = hang_seconds
        self.deadline = deadline

    def wrap(self, call, *args, **kwargs):
        time.sleep(self.hang_seconds)
        if self.hang_seconds > self.deadline:
            raise InjectedFailure(self.scenario, f"exceeded {self.deadline}s deadline")
        return call(*args, **kwargs)


class ToolErrorScenario(Scenario):
    scenario = "tool_error"

    def __init__(self, message: str = "injected tool failure") -> None:
        super().__init__()
        self.message = message

    def wrap(self, call, *args, **kwargs):
        raise InjectedFailure(self.scenario, self.message)


class EmptyResponseScenario(Scenario):
    scenario = "empty_response"
    EMPTY = field(default_factory=lambda: {"items": [], "text": ""})

    def wrap(self, call, *args, **kwargs):
        return type(self).EMPTY


class SchemaMismatchScenario(Scenario):
    scenario = "schema_mismatch"

    def __init__(self, bad_payload: Any = {"items": "not-a-list"}) -> None:
        super().__init__()
        self.bad_payload = bad_payload

    def wrap(self, call, *args, **kwargs):
        return self.bad_payload


class RateLimitScenario(Scenario):
    scenario = "rate_limit"

    def __init__(self, retry_after: float = 0.01) -> None:
        super().__init__()
        self.retry_after = retry_after

    def wrap(self, call, *args, **kwargs):
        time.sleep(self.retry_after)
        raise InjectedFailure(self.scenario, "429 too many requests")


SCENARIOS: dict[str, type[Scenario]] = {
    "timeout": TimeoutScenario,
    "tool_error": ToolErrorScenario,
    "empty_response": EmptyResponseScenario,
    "schema_mismatch":