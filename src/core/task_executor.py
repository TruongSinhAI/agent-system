```python
"""Task pipeline with post-condition verification.

Every completed task passes through a ``verify(task)`` hook that checks the
declared expected outputs (file existence, exit code, schema validation,
non-empty response, regex / JSON-Schema match on the result).

If a task declares no assertions it is reported as ``status=unverified``
rather than ``success``, and the outcome is counted in the metrics counter
alongside success/failure.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional


# --------------------------------------------------------------------------- #
# Outcomes
# --------------------------------------------------------------------------- #

SUCCESS = "success"
FAILURE = "failure"
UNVERIFIED = "unverified"

TERMINAL_STATUSES = (SUCCESS, FAILURE, UNVERIFIED)


@dataclass
class TaskOutcome:
    """Result of a single task execution plus its post-condition check."""

    task_id: str
    status: str                      # success | failure | unverified
    duration_ms: float
    tokens_used: int = 0
    tool_calls: int = 0
    kb_hits: int = 0
    verification_result: Optional["VerificationResult"] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "tokens_used": self.tokens_used,
            "tool_calls": self.tool_calls,
            "kb_hits": self.kb_hits,
            "verification_result": (
                self.verification_result.to_dict()
                if self.verification_result
                else None
            ),
        }


@dataclass
class VerificationResult:
    """Aggregated result of running all assertions for one task."""

    verified: bool                   # True when at least one assertion ran
    passed: bool = True              # False when any assertion failed
    checks: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "verified": self.verified,
            "passed": self.passed,
            "checks": list(self.checks),
        }


@dataclass
class Metrics:
    """Counters for terminal task statuses."""

    success: int = 0
    failure: int = 0
    unverified: int = 0

    def record(self, status: str) -> None:
        if status == SUCCESS:
            self.success += 1
        elif status == FAILURE:
            self.failure += 1
        elif status == UNVERIFIED:
            self.unverified += 1
        else:
            raise ValueError(f"unknown task status: {status!r}")

    def total(self) -> int:
        return self.success + self.failure + self.unverified

    def to_dict(self) -> Dict[str, int]:
        return {
            "success": self.success,
            "failure": self.failure,
            "unverified": self.unverified,
            "total": self.total(),
        }


# --------------------------------------------------------------------------- #
# Assertions
# --------------------------------------------------------------------------- #

@dataclass
class Assertion:
    """A single declared post-condition for a task."""

    kind: str                        # file_exists | exit_code | schema | non_empty | regex | json_schema
    spec: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.kind not in ASSERTION_KINDS:
            raise ValueError(f"unknown assertion kind: {self.kind!r}")


ASSERTION_KINDS = frozenset(
    {"file_exists", "exit_code", "schema", "non_empty", "regex", "json_schema"}
)


def _check_file_exists(result: Dict[str, Any], spec: Dict[str, Any]) -> bool:
    path = spec.get("path")
    if not path:
        return False
    return Path(path).exists()


def _check_exit_code(result: Dict[str, Any], spec: Dict[str, Any]) -> bool:
    expected = spec.get("code", 0)
    return result.get("exit_code") == expected


def _check_schema(result: Dict[str, Any], spec: Dict[str, Any]) -> bool:
    required = spec.get("required") or []
    payload = result.get("result")
    if not isinstance(payload, dict):
        return False
    return all(key in payload for key in required)


def _check_non_empty(result: Dict[str, Any], spec: Dict[str, Any]) -> bool:
    value = result.get("result")
    if value is None:
        return False
    if isinstance(value, (str, list, dict, tuple, set)):
        return len(value) > 0
    return True


def _check_regex(result: Dict[str, Any], spec: Dict[str, Any]) -> bool:
    pattern = spec.get("pattern")
    if not pattern:
        return False
    value = result.get("result")
    if not isinstance(value, str):
        return False
    flags = 0
    if spec.get("ignore_case"):
        flags |= re.IGNORECASE
    if spec.get("multiline"):
        flags |= re.MULTILINE
    return re.search(pattern, value, flags) is not None


def _check_json_schema(result: Dict[str, Any], spec: Dict[str, Any]) -> bool:
    schema = spec.get("schema")
    if not schema:
        return False
    try:
        import jsonschema  # type: ignore
    except ImportError:
        # Fallback: only structural presence checks are possible.
        return _check_schema(result, {"required": schema.get("required", [])})
    try:
        jsonschema.validate(instance=result.get("result"), schema=schema)
    except Exception:
        return False
    return True


_ASSERTION_IMPLS: Dict[str, Callable[[Dict[str, Any], Dict[str, Any]], bool]] = {
    "file_exists": _check_file_exists,
    "exit_code": _check_exit_code,
    "schema": _check_schema,
    "non_empty": _check_non_empty,
    "regex": _check_regex,
    "json_schema": _check_json_schema,
}


# --------------------------------------------------------------------------- #
# Task definition
# --------------------------------------------------------------------------- #

@dataclass
class Task:
    task_id: str
    run: Callable[[], Dict[str, Any]]
    assertions: List[Assertion] = field(default_factory=list)
    tokens_used: int = 0
    tool_calls: int = 0
    kb_hits: int = 0

    def has_assertions(self) -> bool:
        return len(self.assertions) > 0


# --------------------------------------------------------------------------- #
# Verification stage
# --------------------------------------------------------------------------- #

def verify(task: Task) -> VerificationResult:
    """Run the declared post-conditions for ``task``.

    Returns a :class:`VerificationResult` with ``verified=False`` when the task
    declares no assertions at all.
    """
    if not task.has_assertions():
        return VerificationResult(verified=False, passed=True, checks=[])

    checks: List[Dict[str, Any]] = []
    passed = True
    result = task.run()  # idempotent replays are the runner's concern; see below

    for assertion in task.assertions:
        impl = _ASSERTION_IMPLS[assertion.kind]
        try:
            ok = bool(impl(result, assertion.spec))
        except Exception as exc:  # assertion blew up -> treat as failure
            ok = False
            checks.append(
                {"kind": assertion.kind, "spec": assertion.spec, "ok": False, "error": str(exc)}
            )
            passed = False
            continue
        checks.append({"kind": assertion.kind, "spec": assertion.spec, "ok": ok})
        passed = passed and ok

    return VerificationResult(verified=True, passed=passed, checks=checks)


# --------------------------------------------------------------------------- #
# Pipeline
# --------------------------------------------------------------------------- #

class TaskPipeline:
    """Executes tasks and applies the post-condition verification stage."""

    def __init__(self, metrics: Optional[Metrics] = None) -> None:
        self.metrics = metrics or Metrics()
        self.outcomes: List[TaskOutcome] = []

    def run(self, task: Task) -> TaskOutcome:
        started = time.perf_counter()
        try:
            task.run()
            failed = False
        except Exception:
            failed = True
        duration_ms = (time.perf_counter() - started) * 1000.0

        if failed:
            status = FAILURE
            verification = VerificationResult(
                verified=task.has_assertions(), passed=False, checks=[]
            )
        elif not task.has_assertions():
            status = UNVERIFIED
            verification = VerificationResult(