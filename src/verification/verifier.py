```python
"""Post-task verification layer.

Runs after every task completes and emits a continuous ``quality_score``
(0-100) alongside the binary success flag.

Design
------
* :class:`TaskVerifier` holds a list of *pluggable* checks.  Each check is a
  callable that receives the verifier and the task and returns a
  :class:`CheckResult`.  Checks are tagged as either ``hard`` (a failure here
  can never be compensated by a high score) or ``soft`` (contributions to the
  score only).
* Built-in checks:

    - :meth:`TaskVerifier.output_nonempty_check`
    - :meth:`TaskVerifier.schema_check`  (takes ``expected_schema``)
    - :meth:`TaskVerifier.assertion_check`  (takes ``task.acceptance_criteria``)
    - :meth:`TaskVerifier.llm_judge_check`  (takes ``task.prompt``,
      ``task.output`` and ``rubric``)

* A task is only marked ``verified_success`` when **every hard check passes**
  **and** ``quality_score >= QUALITY_THRESHOLD`` (70).  Anything below the
  threshold is routed to the ``needs_review`` queue instead of silently
  counting as success.

Manual re-scoring
-----------------
    python -m src.verification.verify --task-id <id> --replay
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

logger = logging.getLogger("src.verification.verify")

__all__ = [
    "CheckResult",
    "TaskRecord",
    "TaskVerifier",
    "NeedsReviewQueue",
    "VerificationReport",
    "verify_task",
    "QUALITY_THRESHOLD",
    "VERIFIER_VERSION",
]

# --------------------------------------------------------------------------
# constants
# --------------------------------------------------------------------------

VERIFIER_VERSION: str = "1.0.0"
QUALITY_THRESHOLD: int = 70

HARD = "hard"
SOFT = "soft"

STATUS_VERIFIED_SUCCESS = "verified_success"
STATUS_NEEDS_REVIEW = "needs_review"
STATUS_FAILED = "failed"


# --------------------------------------------------------------------------
# data model
# --------------------------------------------------------------------------


@dataclass
class CheckResult:
    """Outcome of a single verification check."""

    name: str
    passed: bool
    detail: str = ""
    severity: str = HARD
    #: 0.0 - 1.0 contribution of this check towards the quality score.
    score: float = 0.0
    #: Weight used when aggregating soft checks into ``quality_score``.
    weight: float = 1.0

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass
class TaskRecord:
    """A task as persisted by the orchestrator / task store."""

    id: str
    prompt: str = ""
    output: str = ""
    status: str = "pending"
    success: bool = False
    acceptance_criteria: Sequence[str] = field(default_factory=list)
    expected_schema: Optional[Mapping[str, Any]] = None
    rubric: Optional[Mapping[str, Any]] = None

    # --- verification fields (added by this layer) -------------------------
    quality_score: Optional[float] = None
    verification_checks: List[Dict[str, Any]] = field(default_factory=list)
    verifier_version: Optional[str] = None
    verified_success: bool = False
    reviewed_at: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TaskRecord":
        known = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class VerificationReport:
    task_id: str
    quality_score: float
    verified_success: bool
    hard_failed: List[str]
    checks: List[CheckResult]
    verifier_version: str
    routed_to: Optional[str] = None
    duration_s: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "quality_score": self.quality_score,
            "verified_success": self.verified_success,
            "hard_failed": self.hard_failed,
            "verification_checks": [c.to_dict() for c in self.checks],
            "verifier_version": self.verifier_version,
            "routed_to": self.routed_to,
            "duration_s": round(self.duration_s, 4),
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, default=str)


# --------------------------------------------------------------------------
# needs-review queue
# --------------------------------------------------------------------------


class NeedsReviewQueue:
    """Append-only queue of tasks that did not clear the quality bar."""

    def __init__(self, path: Optional[os.PathLike | str] = None) -> None:
        raw = path or os.environ.get("NEEDS_REVIEW_QUEUE", "artifacts/needs_review.jsonl")
        self.path = Path(raw)

    def push(self, report: VerificationReport, reason: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "task_id": report.task_id,
            "reason": reason,
            "quality_score": report.quality_score,
            "hard_failed": report.hard_failed,
            "checks": [c.to_dict() for c in report.checks],
            "verifier_version": report.verifier_version,
            "queued_at": time.time(),
        }
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, default=str) + "\n")
        logger.info("task %s routed to needs_review (%s)", report.task_id, reason)

    def drain(self) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        items = [
            json.loads(line)
            for line in self.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.path.unlink()
        return items


# --------------------------------------------------------------------------
# verifier
# --------------------------------------------------------------------------

CheckFn = Callable[..., CheckResult]


class TaskVerifier:
    """Pluggable post-task verifier.

    Example
    -------
    >>> verifier = TaskVerifier()
    >>> verifier.register(TaskVerifier.output_nonempty_check, severity=HARD)
    >>> verifier.register(
    ...     verifier.schema_check,
    ...     expected_schema={"type": "object", "required": ["answer"]},
    ...     severity=HARD,
    ... )
    """

    def __init__(
        self,
        threshold: int = QUALITY_THRESHOLD,
        needs_review_queue: Optional[NeedsReviewQueue] = None,
        llm_judge: Optional[Callable[..., Mapping[str, Any]]] = None,
    ) -> None:
        self.threshold = threshold
        self.queue = needs_review_queue or NeedsReviewQueue()
        self._checks: List[Dict[str, Any]] = []
        self._llm_judge = llm_judge or _default_llm_judge

    # -- registration ------------------------------------------------------

    def register(
        self,
        fn: CheckFn,
        *,
        name: Optional[str] = None,
        severity: str = HARD,
