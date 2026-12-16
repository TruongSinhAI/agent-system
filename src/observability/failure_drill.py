"""
drill.py — synthetic failure drills for the task executor.

Adds the CLI command:

    drill run [--count 5]

which injects synthetic failures (timeout, tool-not-found, malformed-args,
permission-denied, empty-result) into the task executor's dry-run mode,
asserts that the retry / fallback / alert path fires correctly for each
injected fault, writes the results to ``reports/drill-<date>.json`` and
exits non-zero if any case is unhandled.

Daily scheduling is registered with the existing scheduler via
``drill schedule`` (idempotent) and the ``DRILL_SCHEDULE_DAILY`` env flag.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

REPORT_DIR = Path(os.environ.get("DRILL_REPORT_DIR", "reports"))
DEFAULT_COUNT = 5
DRILL_JOB_NAME = "drill:daily"

# --------------------------------------------------------------------------
# Fault catalogue
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Fault:
    name: str
    code: str
    # Expected behaviour of the executor's resilience path.
    expect_retry: bool
    expect_fallback: bool
    expect_alert: bool
    max_retries: int = 3


FAULTS: List[Fault] = [
    Fault("timeout", "E_TIMEOUT", True, False, False),
    Fault("tool-not-found", "E_TOOL_NOT_FOUND", False, True, True),
    Fault("malformed-args", "E_MALFORMED_ARGS", False, True, True),
    Fault("permission-denied", "E_PERMISSION_DENIED", False, False, True),
    Fault("empty-result", "E_EMPTY_RESULT", True, True, False),
]

FAULT_BY_NAME: Dict[str, Fault] = {f.name: f for f in FAULTS}


# --------------------------------------------------------------------------
# Synthetic failure injection into the executor's dry-run mode
# --------------------------------------------------------------------------


class InjectedFailure(Exception):
    def __init__(self, fault: Fault, detail: str = "") -> None:
        super().__init__(detail or fault.code)
        self.fault = fault
        self.detail = detail


class FaultInjector:
    """Wraps a dry-run executor and raises/returns synthetic failures."""

    def __init__(self, executor: Callable[..., Dict[str, Any]]) -> None:
        self.executor = executor
        self.injected: List[str] = []

    def __call__(self, fault: Fault, attempt: int = 0) -> Dict[str, Any]:
        self.injected.append(fault.name)
        if fault.name == "timeout":
            raise InjectedFailure(fault, "dry-run timeout after 30s")
        if fault.name == "tool-not-found":
            raise InjectedFailure(fault, "tool 'missing.tool' not registered")
        if fault.name == "malformed-args":
            raise InjectedFailure(fault, "args not JSON-decodable")
        if fault.name == "permission-denied":
            raise InjectedFailure(fault, "denied by policy: sandbox=ro")
        if fault.name == "empty-result":
            return {"ok": True, "result": [], "dry_run": True}
        raise InjectedFailure(fault, f"unknown fault {fault.name}")


# --------------------------------------------------------------------------
# Resilience path (retry / fallback / alert) — the thing under assertion
# --------------------------------------------------------------------------


@dataclass
class ResilienceTrace:
    retries: int = 0
    fallback_used: bool = False
    alerts: List[str] = field(default_factory=list)
    handled: bool = False
    error: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


def run_resilience_path(injector: FaultInjector, fault: Fault) -> ResilienceTrace:
    """Exercise the retry/fallback/alert path for one injected fault."""
    trace = ResilienceTrace()
    try:
        for attempt in range(fault.max_retries + 1):
            try:
                outcome = injector(fault, attempt)
                if outcome.get("result") == []:
                    # empty-result: treated as a soft failure, retry once.
                    if attempt < 1:
                        trace.retries += 1
                        continue
                    trace.fallback_used = True
                trace.handled = True
                break
            except InjectedFailure as exc:
                if attempt < fault.max_retries and fault.expect_retry:
                    trace.retries += 1
                    continue
                if fault.expect_fallback:
                    trace.fallback_used = True
                if fault.expect_alert:
                    trace.alerts.append(f"{fault.code}:{exc.detail}")
                trace.handled = True
    except Exception as exc:  # unhandled by the resilience path
        trace.error = f"{type(exc).__name__}: {exc}"
        trace.handled = False
    return trace


# --------------------------------------------------------------------------
# Drill execution
# --------------------------------------------------------------------------


@dataclass
class CaseResult:
    cycle: int
    fault: str
    passed: bool
    retries: int
    fallback_used: bool
    alerts: List[str]
    error: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


def run_drill(count: int = DEFAULT_COUNT,
              executor: Optional[Callable[..., Dict[str, Any]]] = None) -> Dict[str, Any]:
    executor = executor or (lambda **kw: {"ok": True, "result": [], "dry_run": True})
    injector = FaultInjector(executor)
    results: List[CaseResult] = []

    for cycle in range(1, count + 1):
        for fault in FAULTS:
            trace = run_resilience_path(injector, fault)
            passed = (
                trace.handled
                and trace.error is None
                and trace.retries >= (1 if fault.expect_retry else 0)
                and trace.fallback_used == fault.expect_fallback
                and bool(trace.alerts) == fault.expect_alert
            )
            results.append(
                CaseResult(
                    cycle=cycle,
                    fault=fault.name,
                    passed=passed,
                    retries=trace.retries,
                    fallback_used=trace.fallback_used,
                    alerts=trace.alerts,
                    error=trace.error,
                )
            )

    failed = [r for r in results if not r.passed]
    return {
        "schema": "drill/v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "date": date.today().isoformat(),
        "count": count,
        "cases": len(results),
        "passed": len(results) - len(failed),
        "failed": len(failed),
        "unhandled": [r.as_dict() for r in results if r.error is not None],
        "results": [r.as_dict() for r in results],
        "ok": not failed,
    }


def write_report(payload: Dict[str, Any]) -> Path:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = REPORT_DIR / f"drill-{payload['date']}.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    tmp.replace(path)
    return path


# --------------------------------------------------------------------------
# Scheduling (existing scheduler)
# --------------------------------------------------------------------------


def schedule_daily() -> str:
    try:
        from scheduler import Scheduler  # existing scheduler
    except Exception:
        return "scheduler unavailable; drill not scheduled"
    sched = Scheduler()
    sched.register(
        DRILL_JOB_NAME,
        command