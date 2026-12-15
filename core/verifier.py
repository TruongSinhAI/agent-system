```python
"""Task runner with an output verification layer.

Every task execution is verified before success is recorded. A task counts as
successful only if it is *verified*; unverified completions are tracked in a
separate `unconfirmed` counter and surfaced in the daily report.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Dict, List, Optional, Sequence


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


# ---------------------------------------------------------------------------
# Task result
# ---------------------------------------------------------------------------


@dataclass
class TaskOutcome:
    task_type: str
    exit_code: Optional[int]
    output: Any
    verification: Dict[str, Any] = field(default_factory=dict)

    @property
    def verified(self) -> bool:
        return bool(self.verification.get("verified", False))


# ---------------------------------------------------------------------------
# Verification layer
# ---------------------------------------------------------------------------


class VerificationLayer:
    """Runs after every task and before success is recorded.

    Checks performed, in order:
      1. exit code equals the expected code for the task type
      2. output is non-empty
      3. schema validity / parse validity for structured outputs
      4. optional per-task-type assertion callback
    """

    def __init__(
        self,
        expected_exit_codes: Optional[Dict[str, int]] = None,
        schemas: Optional[Dict[str, Dict[str, Any]]] = None,
        parsers: Optional[Dict[str, Callable[[Any], Any]]] = None,
        assertions: Optional[Dict[str, Callable[[TaskOutcome], bool]]] = None,
    ) -> None:
        self.expected_exit_codes = expected_exit_codes or {}
        self.schemas = schemas or {}
        self.parsers = parsers or {}
        self.assertions = assertions or {}

    def register_assertion(
        self, task_type: str, callback: Callable[[TaskOutcome], bool]
    ) -> None:
        """Register an optional assertion callback for a task type."""
        self.assertions[task_type] = callback

    def verify(self, outcome: TaskOutcome) -> Dict[str, Any]:
        checks: List[CheckResult] = []
        task_type = outcome.task_type

        checks.append(
            check_exit_code(
                outcome.exit_code, self.expected_exit_codes.get(task_type, 0)
            )
        )
        checks.append(check_non_empty_output(outcome.output))

        schema = self.schemas.get(task_type)
        if schema is not None:
            checks.append(check_schema(outcome.output, schema))

        parser = self.parsers.get(task_type)
        if parser is not None:
            checks.append(check_parse(outcome.output, parser))

        assertion = self.assertions.get(task_type)
        if assertion is not None:
            try:
                ok = bool(assertion(outcome))
                detail = "assertion passed" if ok else "assertion failed"
            except Exception as exc:  # noqa: BLE001
                ok, detail = False, f"assertion error: {exc}"
            checks.append({"name": "assertion", "passed": ok, "detail": detail})

        verified = all(c["passed"] for c in checks) if checks else False
        return {"verified": verified, "checks": checks}


# ---------------------------------------------------------------------------
# Runner + counters
# ---------------------------------------------------------------------------


class TaskRunner:
    def __init__(self, verification: VerificationLayer) -> None:
        self.verification = verification
        self.completed = 0
        self.verified_successes = 0
        self.unconfirmed = 0
        self.log: List[TaskOutcome] = []

    def run(self, task_type: str, fn: Callable[[], Any]) -> TaskOutcome:
        exit_code, output = _invoke(fn)
        outcome = TaskOutcome(task_type, exit_code, output)
        outcome.verification = self.verification.verify(outcome)

        self.completed += 1
        if outcome.verified:
            self.verified_successes += 1
        else:
            self.unconfirmed += 1

        self.log.append(outcome)
        return outcome

    # -- reporting ---------------------------------------------------------

    @property
    def success_rate(self) -> float:
        if self.completed == 0:
            return 0.0
        return self.verified_successes / self.completed

    def daily_report(self, day: Optional[date] = None) -> Dict[str, Any]:
        return {
            "date": (day or date.today()).isoformat(),
            "completed": self.completed,
            "verified_successes": self.verified_successes,
            "unconfirmed": self.unconfirmed,
            "success_rate": round(self.success_rate, 4),
        }

    def render_daily_report(self, day: Optional[date] = None) -> str:
        r = self.daily_report(day)
        return (
            f"Daily report {r['date']}\n"
            f"  completed:          {r['completed']}\n"
            f"  verified successes: {r['verified_successes']}\n"
            f"  unconfirmed:        {r['unconfirmed']}\n"
            f"  success rate:       {r['success_rate']:.2%}\n"
        )


def _invoke(fn: Callable[[], Any]):
    """Call a task function, capturing exit code and output."""
    try:
        result = fn()
    except SystemExit as exc:  # task signalled its own exit code
        return exc.code if isinstance(exc.code, int) else 1, None
    except Exception as exc:  # noqa: BLE001
        return 1, str(exc)
    if isinstance(result, tuple) and len(result) == 2:
        return result
    return 0, result


# ---------------------------------------------------------------------------
# Default wiring
# ---------------------------------------------------------------------------


def default_verification_layer() -> VerificationLayer:
    layer = VerificationLayer(
        schemas={
            "ingest": {"required": ["records", "status"], "types": {"status": str}},
            "score": {"required": ["score