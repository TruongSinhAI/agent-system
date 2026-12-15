```python
"""monitoring/canary.py — failure-path self-test ("canary") for the agent runtime.

The canary exists to prove that the failure path is still wired up correctly.
Happy-path smoke tests go green when everything works; they say nothing about
whether error classification, timeout enforcement, or tool dispatch failures
are still being *recorded*.  When those subsystems rot, the canary is what
notices.

Every 15 minutes the canary runs three synthetic probe tasks, each of which is
guaranteed to fail:

  1. ``probe.schema-violation``  -> a malformed tool call that must be rejected
                                    by the schema validator
                                    (``SchemaViolationError``)
  2. ``probe.timeout``           -> a tool that sleeps past the probe budget
                                    (``TaskTimeoutError``)
  3. ``probe.tool-not-found``    -> a call to a tool that does not exist
                                    (``ToolNotFoundError``)

A probe "passes" only when the task fails **and** the failure is recorded with
the expected error class.  A canary run is *green* only when all three probes
fail with the expected error class; any probe that unexpectedly succeeds,
fails with the wrong class, or raises an uncategorised exception turns the run
red.

Exposure:

  * ``--canary-report``  renders the latest run as JSON (exit code 0 green /
    1 red / 2 unknown), suitable for a cron-driven health check.
  * ``monitoring_canary_last_green_at`` is exported as a unix timestamp metric
    (0.0 when the canary has never been green), alongside
    ``monitoring_canary_last_run_at``, ``monitoring_canary_green`` and
    ``monitoring_canary_stale_seconds``.
  * ``check_canary_alert()`` raises ``CanaryAlert`` when the canary has not run
    green within ``CANARY_ALERT_AFTER_SECONDS`` (default 60 minutes), which
    covers both "run went red" and "scheduler died and never ran at all".

Usage:
    python -m monitoring.canary --canary-report
    python -m monitoring.canary --canary-loop --interval 900
    python -m monitoring.canary --canary-self-test
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

#: How often the canary re-runs the probe suite.
CANARY_INTERVAL_SECONDS: int = 15 * 60

#: Alert once the last *green* run is older than this.  Deliberately 4x the
#: interval so a single missed tick does not page anyone.
CANARY_ALERT_AFTER_SECONDS: int = 60 * 60

#: Per-probe wall-clock budget.
PROBE_TIMEOUT_SECONDS: float = 5.0

#: Metric names.
METRIC_CANARY_LAST_GREEN_AT = "monitoring_canary_last_green_at"
METRIC_CANARY_LAST_RUN_AT = "monitoring_canary_last_run_at"
METRIC_CANARY_GREEN = "monitoring_canary_green"
METRIC_CANARY_STALE_SECONDS = "monitoring_canary_stale_seconds"
METRIC_CANARY_PROBES_TOTAL = "monitoring_canary_probes_total"
METRIC_CANARY_PROBES_FAILED_AS_EXPECTED = "monitoring_canary_probes_failed_as_expected"


def _utcnow() -> float:
    return time.time()


def _iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


# --------------------------------------------------------------------------
# Error taxonomy — the classes the canary asserts against
# --------------------------------------------------------------------------


class CanaryErrorClass(str, Enum):
    """Canonical error classes the probe suite asserts on."""

    SCHEMA_VIOLATION = "schema_violation"
    TIMEOUT = "timeout"
    TOOL_NOT_FOUND = "tool_not_found"
    UNEXPECTED_SUCCESS = "unexpected_success"
    UNEXPECTED_FAILURE = "unexpected_failure"
    UNCLASSIFIED = "unclassified"


class ProbeFailure(Exception):
    """Base class for failures surfaced by the runtime under test."""

    error_class: CanaryErrorClass = CanaryErrorClass.UNCLASSIFIED

    def __init__(self, message: str = "", **details: Any) -> None:
        super().__init__(message)
        self.details = details


class SchemaViolationError(ProbeFailure):
    """A tool call was rejected because it did not match its declared schema."""

    error_class = CanaryErrorClass.SCHEMA_VIOLATION


class TaskTimeoutError(ProbeFailure):
    """A task exceeded its wall-clock budget and was cancelled."""

    error_class = CanaryErrorClass.TIMEOUT


class ToolNotFoundError(ProbeFailure):
    """The requested tool is not registered with the dispatcher."""

    error_class = CanaryErrorClass.TOOL_NOT_FOUND


def classify_failure(exc: BaseException) -> CanaryErrorClass:
    """Map any raised exception onto a :class:`CanaryErrorClass`.

    Anything that is not a known :class:`ProbeFailure` (or a recognisable
    stdlib timeout) is reported as ``UNCLASSIFIED`` — which is itself a
    canary failure, because it means the failure path lost type information.
    """
    if isinstance(exc, ProbeFailure):
        return exc.error_class
    if isinstance(exc, (TimeoutError,)):
        return CanaryErrorClass.TIMEOUT
    return CanaryErrorClass.UNCLASSIFIED


# --------------------------------------------------------------------------
# Synthetic executor used by the self-test
# --------------------------------------------------------------------------


class SyntheticExecutor:
    """A minimal stand-in for the real tool dispatcher.

    It is used by ``--canary-self-test`` to prove the harness itself works:
    each registered probe is wired to a handler that *guarantees* the
    corresponding failure mode.  If the real executor is supplied it is used
    instead, so the same suite can be pointed at production.
    """

    def __init__(self, tools: Optional[Dict[str, Callable[..., Any]]] = None) -> None:
        self._tools: Dict[str, Callable[..., Any]] = dict(tools or {})
        self._schemas: Dict[str, Dict[str, Any]] = {}

    def register(self, name: str, handler: Callable[..., Any], schema: Dict[str, Any]) -> None:
        self._tools[name] = handler
        self._schemas[name] = schema

    # -- probe handlers ---------------------------------------------------

    def _slow_tool(self, delay: float = 30.0) -> str:
        time.sleep(delay)
        return "never reached"

    def _ok_tool(self) -> str:
        return "ok"

    def install_probe_handlers(self) -> None:
        self.register("canary.slow", self._slow_tool, {"type": "object"})
        self.register("canary.ok", self._ok_tool, {"type": "object"})

    # -- dispatch ---------------------------------------------------------

    def call(self, tool: str, arguments: Dict[str, Any], schema: Optional[Dict[str, Any]] = None) -> Any:
        if tool not in self._tools:
            raise ToolNotFoundError(f"tool {tool!r} is not registered", tool=tool)
        effective_schema = schema if schema is not None else self._schemas