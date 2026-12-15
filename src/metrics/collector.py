```python
"""Task execution with outcome-quality instrumentation.

A run is only interesting if we know *how good* the result was.  Merely
not raising is a very weak signal: a handler can return ``None``, an empty
string, or hallucinated prose and still look like a "success" to a bare
``try/except``.

This module therefore separates two questions:

1. *Did the task raise?*  -> ``TaskStatus.FAILED``
2. *Was the result any good?* -> ``verification_score`` in ``[0.0, 1.0]``

A task that completes without error but scores below ``DEGRADED_THRESHOLD``
(0.6) is reported as ``TaskStatus.DEGRADED`` rather than silently counted as a
win.

Verification is pluggable: pass any objects satisfying the :class:`Verifier`
protocol (``name`` attribute + ``verify(task, result)`` method) as
``TaskRunner(verifiers=[...])``.  Three ready-made verifiers are provided:

* :class:`SchemaVerifier`    - structural/type validation of the payload
* :class:`OutputLengthVerifier` - emptiness and length bounds
* :class:`LLMJudgeVerifier`  - rubric scoring for freeform text
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    runtime_checkable,
)

__all__ = [
    "TaskStatus",
    "TaskOutcome",
    "VerificationReport",
    "Verifier",
    "SchemaVerifier",
    "OutputLengthVerifier",
    "LLMJudgeVerifier",
    "TaskRunner",
    "DEGRADED_THRESHOLD",
]

#: A task that finishes without raising but scores below this is `degraded`.
DEGRADED_THRESHOLD = 0.6


# --------------------------------------------------------------------------- #
# Outcome model
# --------------------------------------------------------------------------- #
class TaskStatus(str, Enum):
    """Terminal state of a task run."""

    SUCCESS = "success"
    DEGRADED = "degraded"
    FAILED = "failed"

    def __str__(self) -> str:  # pragma: no cover - cosmetic
        return self.value


@dataclass
class TaskOutcome:
    """The measured result of a single task run.

    Attributes:
        status: ``success`` | ``degraded`` | ``failed``.
        verification_score: Outcome quality in ``[0.0, 1.0]``.  ``0.0`` for a
            run that raised, or for a run with no verifiers configured.
        verifier: Name of the check that produced ``verification_score``
            (the weakest link in the chain, or ``"unverified"``).
        latency_ms: Wall-clock duration of the run, in milliseconds.
        error: Exception raised by the handler, if any.
        result: Raw handler return value (kept for post-hoc inspection).
        reports: Per-verifier breakdown, useful for debugging a low score.
    """

    status: TaskStatus
    verification_score: float
    verifier: str
    latency_ms: float
    error: Optional[BaseException] = None
    result: Any = None
    reports: List["VerificationReport"] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when the run is a clean, verified success."""
        return self.status is TaskStatus.SUCCESS

    @property
    def degraded(self) -> bool:
        return self.status is TaskStatus.DEGRADED

    @property
    def failed(self) -> bool:
        return self.status is TaskStatus.FAILED

    def to_dict(self) -> Dict[str, Any]:
        """JSON-friendly projection (exception becomes its repr)."""
        return {
            "status": self.status.value,
            "verification_score": round(self.verification_score, 4),
            "verifier": self.verifier,
            "latency_ms": round(self.latency_ms, 3),
            "error": repr(self.error) if self.error is not None else None,
            "reports": [report.to_dict() for report in self.reports],
        }


def classify(error: Optional[BaseException], score: float, threshold: float = DEGRADED_THRESHOLD) -> TaskStatus:
    """Map an exception + score pair onto a :class:`TaskStatus`."""
    if error is not None:
        return TaskStatus.FAILED
    return TaskStatus.SUCCESS if score >= threshold else TaskStatus.DEGRADED


# --------------------------------------------------------------------------- #
# Verification
# --------------------------------------------------------------------------- #
@dataclass
class VerificationReport:
    """Result of one verifier."""

    verifier: str
    score: float
    details: Optional[Mapping[str, Any]] = None
    skipped: bool = False

    def __post_init__(self) -> None:
        self.score = clamp01(self.score)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "verifier": self.verifier,
            "score": round