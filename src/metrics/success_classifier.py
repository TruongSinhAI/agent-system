```python
"""
Outcome classification and goal verification for the scheduled task runner.

Why this module exists
----------------------
Historically the runner reported 318 tasks / 100.0% success / 0 failures over
7 days. That combination is statistically implausible for this workload and is
almost certainly one of:

  a) the failure detector is a no-op (never returns False),
  b) exceptions are swallowed somewhere between the task and the reporter, or
  c) "success" was defined as "no exception escaped", not "the goal was met".

This module fixes the reporting semantics and makes the detector itself testable:

  1. `TaskOutcome` — an explicit five-state enum. `partial` and `timeout` are
     currently *mapped* to success for backwards-compatible dashboards, but the
     mapping is isolated in `is_success()` and is the single place to change.
  2. `verify_goal()` — a per-task-type check that the declared output artifact
     exists and passes schema validation. Success is now a positive assertion,
     not the absence of an exception.
  3. `run_weekly_self_test()` — injects 3 known-bad canary tasks and asserts the
     detector flags all 3. Raises `SelfTestFailure` (loudly, never swallowed) if
     the detector misses any of them.

Nothing in here may be imported by a code path that catches bare `Exception`
and continues. See `SelfTestFailure`.
"""

from __future__ import annotations

import enum
import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

log = logging.getLogger("runner.outcome")


# ---------------------------------------------------------------------------
# 1. Explicit outcome taxonomy
# ---------------------------------------------------------------------------


class TaskOutcome(enum.Enum):
    """The five states a task may end in.

    There is deliberately no `success` state: success is split into
    `verified_success` (goal confirmed by `verify_goal()`) and
    `unverified_success` (task returned without raising, but the goal was never
    checked). Only the former is evidence that the system works.
    """

    VERIFIED_SUCCESS = "verified_success"
    UNVERIFIED_SUCCESS = "unverified_success"
    PARTIAL = "partial"
    FAILED = "failed"
    TIMEOUT = "timeout"


# Legacy dashboards counted partial + timeout as green. That mapping is preserved
# here so this change is behaviour-neutral for reporting, but it is now explicit,
# greppable, and covered by tests. Flip these to False to tighten the SLO.
_SUCCESS_EQUIVALENTS: Mapping[TaskOutcome, bool] = {
    TaskOutcome.VERIFIED_SUCCESS: True,
    TaskOutcome.UNVERIFIED_SUCCESS: False,
    TaskOutcome.PARTIAL: True,   # <-- legacy mapping; audit before changing
    TaskOutcome.FAILED: False,
    TaskOutcome.TIMEOUT: True,   # <-- legacy mapping; audit before changing
}


def is_success(outcome: TaskOutcome) -> bool:
    """Single source of truth for "does this count as success"."""
    try:
        return _SUCCESS_EQUIVALENTS[outcome]
    except KeyError:  # pragma: no cover - defensive
        raise ValueError(f"unclassified outcome: {outcome!r}") from None


def classify(
    *,
    raised: Optional[BaseException] = None,
    timed_out: bool = False,
    verified: bool = False,
    partial_signals: Iterable[str] = (),
) -> TaskOutcome:
    """Derive an outcome from raw execution facts.

    Order matters: timeout wins over failure wins over partial wins over
    verification. A task that raised cannot be a success of any kind.
    """
    partial_signals = list(partial_signals)
    if raised is not None:
        return TaskOutcome.FAILED
    if timed_out:
        return TaskOutcome.TIMEOUT
    if partial_signals:
        return TaskOutcome.PARTIAL
    if verified:
        return TaskOutcome.VERIFIED_SUCCESS
    return TaskOutcome.UNVERIFIED_SUCCESS


# ---------------------------------------------------------------------------
# 2. Goal verification
# ---------------------------------------------------------------------------


class VerificationError(Exception):
    """Raised when a declared goal cannot be confirmed."""


class SchemaError(VerificationError):
    """Raised when an artifact exists but does not satisfy its schema."""


@dataclass(frozen=True)
class ArtifactSpec:
    """A task's declared output and how to validate it."""

    path: Path
    schema_name: str
    min_bytes: int = 1
    required_keys: Sequence[str] = ()

    def describe(self) -> str:
        return f"{self.schema_name}@{self.path}"


@dataclass
class VerificationResult:
    ok: bool
    reason: str
    artifact: Optional[str] = None

    def __bool__(self) -> bool:
        return self.ok


class SchemaRegistry:
    """Minimal schema validator.

    Deliberately strict-by-default: unknown keys are rejected, required keys
    must be present, and the payload must be a JSON object. This is the piece
    that used to be skipped, which is how "no exception" came to mean "done".
    """

    def __init__(self) -> None:
        self._schemas: Dict[str, Dict[str, Any]] = {}

    def register(self, name: str, *, required: Sequence[str] = (),
                 allowed: Optional[Sequence[str]] = None) -> None:
        self._schemas[name] = {
            "required": list(required),
            "allowed": list(allowed) if allowed is not None else None,
        }

    def validate(self, name: str, payload: Any) -> None:
        if name not in self._schemas:
            raise SchemaError(f"no schema registered for {name!r}")
        spec = self._schemas[name]

        if not isinstance(payload, dict):
            raise SchemaError(f"{name}: payload is {type(payload).__name__}, expected object")

        missing = [k for k in spec["required"] if k not in payload]
        if missing:
            raise SchemaError(f"{name}: missing required keys {missing}")

        allowed = spec["allowed"]
        if allowed is not None:
            extra = [k for k in payload if k not in allowed]
            if extra:
                raise SchemaError(f"{name}: unexpected keys {extra}")

        if payload.get("status") in (None, "", "unknown"):
            raise SchemaError(f"{name}: status is unset")


def verify_goal(spec: ArtifactSpec, registry: SchemaRegistry) -> VerificationResult:
    """Check that the declared artifact exists and passes schema validation.

    Returns a `VerificationResult` rather than raising, so the caller can record
    *why* a goal was unverified. Raises only on programmer error.
    """
    if not spec.path.exists():
        return VerificationResult(False, f"artifact missing: {spec.describe()}", spec.describe())

    try:
        size = spec.path.stat().st_size
    except OSError as exc:
        return VerificationResult(False, f"artifact unreadable: {exc}", spec.describe())

    if size < spec.min_bytes:
        return VerificationResult(
            False,
            f"artifact too small: {size}B < {spec.min_bytes}B ({spec.describe()})",
            spec.describe(),
        )

    try:
        payload = json.loads(spec.path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return VerificationResult(False, f"artifact not valid JSON: {exc}", spec.describe())

    try:
        registry.validate(spec.schema_name, payload)
    except SchemaError as exc:
        return VerificationResult(False, f"schema violation: {exc}", spec.describe())

    absent = [k for k in spec.required_keys if k not in payload]
    if absent:
        return VerificationResult(
            False, f"artifact missing declared fields {absent}", spec.describe()
        )

    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:12]
    return VerificationResult(
        True,
        f"verified {spec.describe()} (sha256:{digest})",
        spec.describe(),
    )


# Per-task-type verifiers. A task type with no entry here can never report
# verified_success — it degrades to unverified_success, which is the honest
# answer when we have no idea how to check the goal.
_VERIFIERS: Dict[str, Callable[[Mapping[str, Any]], Optional[ArtifactSpec]]] = {}


def register_verifier(task_type: str):
    def deco(fn: Callable[[Mapping[str, Any]], Optional[ArtifactSpec]]):
       