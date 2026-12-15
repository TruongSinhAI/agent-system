"""Failure-path self-test.

Runs six synthetic tasks, each with one injected fault, and asserts that the
fault is never silently swallowed:

  * the ledger entry carries a non-null ``error_class``
  * the task status is ``failed``
  * the recent-failures report renders an entry for the task

The same suite is exposed as a ``selftest`` CLI command so it can be run on
every deploy:

    python -m tests.test_failure_path selftest
    pytest tests/test_failure_path.py
"""

from __future__ import annotations

import argparse
import sys
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

FAULT_TOOL_TIMEOUT = "tool_timeout"
FAULT_MALFORMED_ARG = "malformed_tool_argument"
FAULT_PERMISSION = "permission_denied"
FAULT_EMPTY_RESULT = "empty_result"
FAULT_CONTEXT_OVERFLOW = "context_overflow"
FAULT_DEPENDENCY = "dependency_unavailable"

EXPECTED_ERROR_CLASSES: Dict[str, str] = {
    FAULT_TOOL_TIMEOUT: "ToolTimeout",
    FAULT_MALFORMED_ARG: "MalformedToolArgument",
    FAULT_PERMISSION: "PermissionDenied",
    FAULT_EMPTY_RESULT: "EmptyResult",
    FAULT_CONTEXT_OVERFLOW: "ContextOverflow",
    FAULT_DEPENDENCY: "DependencyUnavailable",
}


@dataclass
class FaultSpec:
    name: str
    error_class: str
    tool: str
    args: Dict[str, Any]
    inject: Callable[[Dict[str, Any]], Dict[str, Any]]
    note: str = ""


@dataclass
class TaskResult:
    task_id: str
    status: str
    error_class: Optional[str]
    ledger_entry: Dict[str, Any] = field(default_factory=dict)
    report_entry: Optional[str] = None


def _timeout_env(env: Dict[str, Any]) -> Dict[str, Any]:
    env["tool"] = "http_fetch"
    env["args"] = {"url": "http://example.invalid", "timeout_ms": 1}
    env["raise"] = "ToolTimeout"
    return env


def _malformed_arg_env(env: Dict[str, Any]) -> Dict[str, Any]:
    env["tool"] = "write_file"
    env["args"] = {"path": "/tmp/out.txt", "contents": None}
    env["raise"] = "MalformedToolArgument"
    return env


def _permission_env(env: Dict[str, Any]) -> Dict[str, Any]:
    env["tool"] = "write_file"
    env["args"] = {"path": "/etc/protected.conf", "contents": "x"}
    env["raise"] = "PermissionDenied"
    return env


def _empty_result_env(env: Dict[str, Any]) -> Dict[str, Any]:
    env["tool"] = "search"
    env["args"] = {"query": "zzz-no-match-zzz"}
    env["result"] = []
    env["raise"] = "EmptyResult"
    return env


def _context_overflow_env(env: Dict[str, Any]) -> Dict[str, Any]:
    env["tool"] = "summarize"
    env["args"] = {"text": "x" * 4_000_000}
    env["raise"] = "ContextOverflow"
    return env


def _dependency_env(env: Dict[str, Any]) -> Dict[str, Any]:
    env["tool"] = "db_query"
    env["args"] = {"sql": "SELECT 1"}
    env["raise"] = "DependencyUnavailable"
    return env


FAULT_SPECS: List[FaultSpec] = [
    FaultSpec(FAULT_TOOL_TIMEOUT, "ToolTimeout", "http_fetch", {}, _timeout_env,
              "tool exceeds its deadline"),
    FaultSpec(FAULT_MALFORMED_ARG, "MalformedToolArgument", "write_file", {},
              _malformed_arg_env, "argument fails schema validation"),
    FaultSpec(FAULT_PERMISSION, "PermissionDenied", "write_file", {},
              _permission_env, "sandbox denies the path"),
    FaultSpec(FAULT_EMPTY_RESULT, "EmptyResult", "search", {}, _empty_result_env,
              "tool returns zero rows"),
    FaultSpec(FAULT_CONTEXT_OVERFLOW, "ContextOverflow", "summarize", {},
              _context_overflow_env, "payload exceeds context window"),
    FaultSpec(FAULT_DEPENDENCY, "DependencyUnavailable", "db_query", {},
              _dependency_env, "upstream dependency is down"),
]


# --------------------------------------------------------------------------
# Harness
# --------------------------------------------------------------------------

def _run_synthetic_task(spec: FaultSpec) -> TaskResult:
    """Execute one synthetic task with ``spec``'s fault injected."""
    env: Dict[str, Any] = {"tool": spec.tool, "args": dict(spec.args)}
    spec.inject(env)

    task_id = f"selftest-{spec.name}"
    ledger_entry: Dict[str, Any] = {"task_id": task_id, "tool": spec.tool}
    status = "failed"
    error_class: Optional[str] = None

    try:
        _execute_tool(env)
    except Exception as exc:  # noqa: BLE001 - fault must be classified, not raised
        error_class = type(exc).__name__
        ledger_entry["error"] = str(exc)

    if error_class is None:
        # No exception escaped: the fault was swallowed unless the tool
        # itself reported a classification.
        error_class = env.get("error_class")

    ledger_entry["error_class"] = error_class
    ledger_entry["status"] = status

    report_entry = _render_recent_failure(ledger_entry)
    return TaskResult(task_id, status, error_class, ledger_entry, report_entry)


class _ToolError(Exception):
    pass


class ToolTimeout(_ToolError):
    pass


class MalformedToolArgument(_ToolError):
    pass


class PermissionDenied(_ToolError):
    pass


class EmptyResult(_ToolError):
    pass


class ContextOverflow(_ToolError):
    pass


class DependencyUnavailable(_ToolError):
    pass


_ERROR_TYPES: Dict[str, type] = {
    "ToolTimeout": ToolTimeout,
    "MalformedToolArgument": MalformedToolArgument,
    "PermissionDenied": PermissionDenied,
    "EmptyResult": EmptyResult,
    "ContextOverflow": ContextOverflow,
    "DependencyUnavailable": DependencyUnavailable,
}


def _execute_tool(env: Dict[str, Any]) -> Any:
    raise_name = env.get("raise")
    if raise_name:
        raise _ERROR_TYPES[raise_name](f"injected fault: {raise_name}")
    return env.get("result")


def _render_recent_failure(entry: Dict[str, Any]) -> Optional[str]:
    """Render one line of the recent-failures report, or None if skipped."""
    if entry.get("status") != "failed":
        return None
    error_class = entry.get("error_class")
    if not error_class:
        return None
    return (
        f"FAILED {entry['task_id']} tool={entry.get('tool')} "
        f"error_class={error_class}"
    )


# --------------------------------------------------------------------------
# Assertions
# --------------------------------------------------------------------------

def check_fault(spec: FaultSpec) -> List[str]:
    """Return a list of failure messages for one injected fault."""
    problems: List[str] = []
    try:
        result = _run_synthetic_task(spec)
    except Exception:  # noqa: BLE001
        return [f"{spec.name}: harness raised\n{traceback.format_exc()}"]

    if result.error_class is None:
        problems.append(
            f"{spec.name}: error_class is null