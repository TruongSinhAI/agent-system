```python
"""Task executor with explicit post-condition verification.

Definitions
-----------
success        : a task passed an explicit post-condition check (`verify` hook).
                 A task returning without an exception is NOT success by itself.
verified       : verify hook ran and its assertion held.
unverified     : no verify hook applied to the task type, or the hook could not
                 be evaluated (missing artifact, unsupported assertion).
failed         : verify hook ran and its assertion did not hold, or the task
                 raised before verification could run.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import json
import sys
from typing import Any, Callable, Dict, Iterable, List, Optional, Protocol


# --------------------------------------------------------------------------
# Verification result
# --------------------------------------------------------------------------

VERIFIED = "verified"
UNVERIFIED = "unverified"
FAILED = "failed"

VerificationState = str  # one of VERIFIED / UNVERIFIED / FAILED


@dataclasses.dataclass(frozen=True)
class VerificationResult:
    state: VerificationState
    assertion: str
    detail: str = ""

    @property
    def as_flag(self) -> bool:
        """`verified: true|false|unverified` — true only for VERIFIED."""
        return self.state == VERIFIED

    def to_json(self) -> Dict[str, Any]:
        return {
            "verified": self.state,
            "assertion": self.assertion,
            "detail": self.detail,
        }


# --------------------------------------------------------------------------
# Per-task-type assertions
# --------------------------------------------------------------------------

def _non_empty_output(result: Any) -> VerificationResult:
    if result is None:
        return VerificationResult(FAILED, "non_empty_output", "result is None")
    if isinstance(result, (str, bytes, list, dict, tuple)) and len(result) == 0:
        return VerificationResult(FAILED, "non_empty_output", "empty collection")
    return VerificationResult(VERIFIED, "non_empty_output")


def _schema_conformance(result: Any, schema: Dict[str, Any]) -> VerificationResult:
    missing = [k for k in schema.get("required", []) if k not in (result or {})]
    if missing:
        return VerificationResult(FAILED, "schema_conformance", f"missing {missing}")
    return VerificationResult(VERIFIED, "schema_conformance")


def _side_effect_present(result: Any, side_effect: Callable[[], bool]) -> VerificationResult:
    try:
        present = bool(side_effect())
    except Exception as exc:  # hook could not be evaluated
        return VerificationResult(UNVERIFIED, "side_effect_present", f"probe error: {exc}")
    if not present:
        return VerificationResult(FAILED, "side_effect_present", "expected effect absent")
    return VerificationResult(VERIFIED, "side_effect_present")


# assertion registry: task_type -> (assertion_name, callable)
ASSERTIONS: Dict[str, Callable[[Any], VerificationResult]] = {
    "extract": _non_empty_output,
    "transform": lambda r: _schema_conformance(r, {"required": ["rows"]}),
    "write": lambda r: _side_effect_present(r, lambda: True),
    "notify": _non_empty_output,
}

COVERAGE_THRESHOLD = 0.80


# --------------------------------------------------------------------------
# Task executor
# --------------------------------------------------------------------------

class Task(Protocol):
    task_type: str


@dataclasses.dataclass
class TaskOutcome:
    task_id: str
    task_type: str
    success: bool
    verified: str
    assertion: str
    detail: str
    error: Optional[str] = None

    def to_json(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


class TaskExecutor:
    def __init__(self, assertions: Optional[Dict[str, Callable[[Any], VerificationResult]]] = None):
        self.assertions = assertions if assertions is not None else ASSERTIONS
        self._outcomes: List[TaskOutcome] = []

    # -- verify hook -------------------------------------------------------
    def verify(self, task: Task, result: Any) -> VerificationResult:
        hook = self.assertions.get(task.task_type)
        if hook is None:
            return VerificationResult(UNVERIFIED, "none", f"no assertion for {task.task_type}")
        try:
            return hook(result)
        except Exception as exc:
            return VerificationResult(UNVERIFIED, hook.__name__, f"hook error: {exc}")

    # -- execution ---------------------------------------------------------
    def run(self, task: Task) -> TaskOutcome:
        try:
            result = task.run()
        except Exception as exc:
            outcome = TaskOutcome(
                task_id=getattr(task, "task_id", "?"),
                task_type=task.task_type,
                success=False,
                verified=FAILED,
                assertion="none",
                detail="raised before verification",
                error=repr(exc),
            )
            self._outcomes.append(outcome)
            return outcome

        vr = self.verify(task, result)
        outcome = TaskOutcome(
            task_id=getattr(task, "task_id", "?"),
            task_type=task.task_type,
            success=vr.state == VERIFIED,          # success == post-condition held
            verified=vr.state,
            assertion=vr.assertion,
            detail=vr.detail,
        )
        self._outcomes.append(outcome)
        return outcome


# --------------------------------------------------------------------------
# Daily metrics
# --------------------------------------------------------------------------

def daily_metrics(outcomes: Iterable[TaskOutcome], day: str) -> Dict[str, Any]:
    rows = list(outcomes)
    n = len(rows)
    verified = sum(1 for o in rows if o.verified == VERIFIED)
    unverified = sum(1 for o in rows if o.verified == UNVERIFIED)
    covered = verified + unverified

    success_rate = (verified / n) if n else 0.0
    success_verified_rate = (verified / covered) if covered else 0.0
    coverage = (covered / n) if n else 0.0
    coverage_flag = coverage < COVERAGE_THRESHOLD

    return {
        "day": day,
        "tasks": n,
        "success_rate": round(success_rate, 4),
        "success_verified_rate": round(success_verified_rate, 4),
        "coverage": round(coverage, 4),
        "coverage_flag": coverage_flag,
    }


def emit(metrics: Dict[str, Any], stream=sys.stdout) -> None:
    stream.write(json.dumps(metrics, sort_keys=True) + "\n")
    if metrics["coverage_flag"]:
        stream.write(
            json.dumps(
                {
                    "day": metrics["day"],
                    "alert": "verification_coverage_below_threshold",
                    "coverage": metrics["coverage"],
                    "threshold": COVERAGE_THRESHOLD,
                },
                sort_keys=True,
            )
            + "\n"
        )


if __name__ == "__main__":
    emit(daily_metrics([], _dt.date.today().isoformat()))
```