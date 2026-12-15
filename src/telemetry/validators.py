```python
"""Silent-failure detection for task execution.

A run of 759 tasks at 100.0% success with 0 failures across 7 days is not a
healthy signal; it is a signal that success is being *self-reported* by the
worker rather than *verified* by an independent check.  This module adds a
third metric, ``verified_success_rate``, computed by independently inspecting
each task result, and warns when it diverges from the self-reported
``success_rate`` by more than 5 percentage points.

Three checks are performed by :func:`validate_result`:

  (a) output schema conformance against the task's declared output contract,
  (b) non-empty / non-placeholder content (``TODO``, ``N/A``, truncation
      markers, empty containers),
  (c) an optional per-task-type assertion hook registered with
      :func:`validator`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

__all__ = [
    "ValidationVerdict",
    "CheckStatus",
    "CheckResult",
    "validator",
    "get_validator",
    "registered_validators",
    "validate_result",
    "VerifiedRunMetrics",
    "compute_metrics",
    "GapWarning",
]


# --------------------------------------------------------------------------
# (b) placeholder / truncation detection
# --------------------------------------------------------------------------

_PLACEHOLDER_PATTERNS: Sequence[re.Pattern] = (
    re.compile(r"^\s*TODO\b.*$", re.IGNORECASE),
    re.compile(r"^\s*TBD\b.*$", re.IGNORECASE),
    re.compile(r"^\s*N\s*/\s*A\s*\.?\s*$", re.IGNORECASE),
    re.compile(r"^\s*NA\s*\.?\s*$"),
    re.compile(r"^\s*none\s*$", re.IGNORECASE),
    re.compile(r"^\s*null\s*$", re.IGNORECASE),
    re.compile(r"^\s*<[^<>]{0,40}>\s*$"),                      # <placeholder>
    re.compile(r"^\s*\{\{.*?\}\}\s*$"),                        # {{unrendered}}
    re.compile(r"^\s*\.\.\.\s*$"),                             # bare ellipsis
    re.compile(r"[\.\u2026]{3}\s*(truncated|cut|continued)", re.IGNORECASE),
    re.compile(r"\[\s*truncated\s*\]", re.IGNORECASE),
    re.compile(r"<<<\s*TRUNCATED\s*>>>", re.IGNORECASE),
    re.compile(r"^\s*not\s+implemented\s*$", re.IGNORECASE),
    re.compile(r"^\s*no\s+output\s*$", re.IGNORECASE),
)

_EMPTY_CONTAINERS: Sequence[type] = (list, tuple, set, frozenset, dict, str, bytes)


def _is_placeholder(value: Any) -> Optional[str]:
    """Return a human-readable reason if *value* is empty or a placeholder."""
    if value is None:
        return "result is None"
    if isinstance(value, _EMPTY_CONTAINERS) and len(value) == 0:
        return f"empty {type(value).__name__}"
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return "result is blank whitespace"
    for pattern in _PLACEHOLDER_PATTERNS:
        if pattern.search(text):
            return f"placeholder content matching {pattern.pattern!r}"
    return None


# --------------------------------------------------------------------------
# (a) output contract conformance
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class OutputContract:
    """Minimal declaration of what a task's output must look like."""

    required_keys: Sequence[str] = ()
    optional_keys: Sequence[str] = ()
    types: Mapping[str, type] = field(default_factory=dict)
    min_items: Optional[int] = None
    max_items: Optional[int] = None

    def check(self, result: Any) -> List[str]:
        errors: List[str] = []
        if not isinstance(result, Mapping):
            if self.required_keys or self.types:
                errors.append(
                    f"contract expects a mapping, got {type(result).__name__}"
                )
                return errors
            return errors
        for key in self.required_keys:
            if key not in result:
                errors.append(f"missing required key {key!r}")
        allowed = set(self.required_keys) | set(self.optional_keys)
        if allowed:
            for key in result:
                if key not in allowed:
                    errors.append(f"unexpected key {key!r}")
        for key, expected in self.types.items():
            if key in result and not isinstance(result[key], expected):
                errors.append(
                    f"key {key!r} expected {expected.__name__}, "
                    f"got {type(result[key]).__name__}"
                )
        if self.min_items is not None and len(result) < self.min_items:
            errors.append(f"expected >= {self.min_items} keys, got {len(result)}")
        if self.max_items is not None and len(result) > self.max_items:
            errors.append(f"expected <= {self.max_items} keys, got {len(result)}")
        return errors


# --------------------------------------------------------------------------
# verdicts
# --------------------------------------------------------------------------

class CheckStatus(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    SKIP = "skip"


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: CheckStatus
    detail: str = ""


@dataclass(frozen=True)
class ValidationVerdict:
    """Outcome of independently validating a single task result."""

    task_id: str
    verified: bool
    checks: Sequence[CheckResult]
    reasons: Sequence[str] = ()

    @property
    def failures(self) -> List[CheckResult]:
        return [c for c in self.checks if c.status is CheckStatus.FAIL]

    def __str__(self) -> str:  # pragma: no cover - cosmetic
        mark = "VERIFIED" if self.verified else "UNVERIFIED"
        return f"{mark} {self.task_id}: {'; '.join(self.reasons) or 'ok'}"


# --------------------------------------------------------------------------
# (c) per-task-type assertion hooks
# --------------------------------------------------------------------------

_VALIDATORS: Dict[str, Callable[[Any, Any], Optional[str]]] = {}


def validator(task_type: str) -> Callable[
    [Callable[[Any, Any], Optional[str]]], Callable[[Any, Any], Optional[str]]
]:
    """Register an assertion hook for a task type.

    The hook receives ``(task, result)`` and returns ``None`` when the result
    is acceptable, or a string describing the violation.
    """

    def decorate(fn: Callable[[Any, Any], Optional[str]]):
        _VALIDATORS[task_type] = fn
        return fn

    return decorate


def get_validator(task_type: str) -> Optional[Callable[[Any, Any], Optional[str]]]:
    return _VALIDATORS.get(task_type)


def registered_validators() -> Sequence[str]:
    return tuple(sorted(_VALIDATORS))


# --------------------------------------------------------------------------
# the detector
# --------------------------------------------------------------------------

def validate_result(task: Any, result: Any) -> ValidationVerdict:
    """Independently verify *result* against *task*.

    *task* may be a mapping (``{"id", "type", "contract"}``) or any object
    exposing ``id`` / ``task_type`` / ``output_contract`` attributes.
    """
    task_id = _task_attr(task, "id", default="<unknown>")
    task_type = _task_attr(task, "task_type", _task_attr(task, "type", default=""))
    contract = _task_attr(task, "output_contract", None)

    checks: List[CheckResult] = []
    reasons: List[str] = []

    # (a) schema conformance
    if contract is None:
        checks.append(CheckResult("schema", CheckStatus.SKIP, "no output contract declared"))
    else:
        errors = contract.check(result) if isinstance(contract, OutputContract) else []
        if errors:
            checks.append(CheckResult("schema", CheckStatus.FAIL, "; ".join(errors)))
            reasons.extend(errors)
        else:
            checks.append(CheckResult("schema", CheckStatus.PASS))

    # (b) placeholder / emptiness
    reason = _is_placeholder(result)
    if reason is not None:
        checks.append(C