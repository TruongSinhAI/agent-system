```python
"""success_judge.py

SuccessJudge — replaces boolean, self-reported task success with a scored verdict.

Historically a task was recorded as ``success: true`` because the agent that ran
it said so.  That signal is unusable for learning: it conflates "the agent
believed it finished" with "the finished artefact is actually correct".

``SuccessJudge`` adjudicates every completed task with three independent checks
and emits a continuous score instead of a boolean:

1. **Schema validation** — the task output is checked against the contract the
   task declared when it was created (``task.contract`` / ``task.output_schema``).
   A task that cannot be validated against its own contract has not completed.
2. **Independent re-execution / assertion pass** — for deterministic tasks the
   judge re-runs the task (or its declared assertions) in a fresh context and
   compares the produced artefact against the expected result.  The judge never
   trusts the producing agent's own transcript.
3. **LLM rubric grade** — for open-ended tasks (summaries, analyses, refactors,
   prose) there is no oracle, so a separate grader call scores the artefact
   against the task's rubric on a 0..1 scale.

The resulting ``verification_score`` (float 0..1) and ``verification_method``
(str) are written back onto **both** the task record and the derived knowledge
entry, so downstream retrieval and replay always carry the provenance of the
claim.

Tasks scoring below ``SOFT_FAILURE_THRESHOLD`` (0.7) are appended to
``data/metrics/soft_failures.jsonl`` as ``soft_failures``.  These are the
interesting cases: the pipeline believes it produced knowledge, but the evidence
does not support it.  They are quarantined rather than deleted, so the corpus
can be repaired or pruned later without re-running the work.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_METRICS_DIR = Path("data/metrics")
SOFT_FAILURES_FILENAME = "soft_failures.jsonl"

#: Below this score a task is not treated as a clean success.
SOFT_FAILURE_THRESHOLD = 0.7

# Task kinds
KIND_DETERMINISTIC = "deterministic"
KIND_OPEN_ENDED = "open_ended"
KIND_HYBRID = "hybrid"

# Verification methods (human readable, stable strings for aggregation)
METHOD_SCHEMA_ONLY = "schema"
METHOD_SCHEMA_ASSERTIONS = "schema+assertions"
METHOD_SCHEMA_REEXECUTION = "schema+reexecution"
METHOD_SCHEMA_REEXECUTION_ASSERTIONS = "schema+reexecution+assertions"
METHOD_RUBRIC = "rubric"
METHOD_SCHEMA_RUBRIC = "schema+rubric"
METHOD_UNVERIFIED = "unverified"

# Check identifiers
CHECK_SCHEMA = "schema_validation"
CHECK_REEXECUTION = "reexecution"
CHECK_ASSERTIONS = "assertions"
CHECK_RUBRIC = "rubric_grade"

#: Relative weight of each check when more than one is available for a task.
#: Checks that cannot run are dropped and the remaining weights are renormalised,
#: so a task with partial evidence is never silently scored as fully verified.
DEFAULT_CHECK_WEIGHTS: Dict[str, float] = {
    CHECK_SCHEMA: 0.25,
    CHECK_REEXECUTION: 0.40,
    CHECK_ASSERTIONS: 0.20,
    CHECK_RUBRIC: 0.35,
}


# --------------------------------------------------------------------------- #
# Result containers
# --------------------------------------------------------------------------- #


@dataclass
class CheckResult:
    """Outcome of a single verification check."""

    name: str
    ran: bool
    score: Optional[float] = None
    passed: bool = False
    detail: str = ""
    evidence: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "ran": self.ran,
            "score": None if self.score is None else round(float(self.score), 4),
            "passed": self.passed,
            "detail": self.detail,
            "evidence": self.evidence,
        }


@dataclass
class VerificationResult:
    """The judge's verdict for one task execution."""

    task_id: str
    score: float
    method: str
    checks: List[CheckResult] = field(default_factory=list)
    threshold: float = SOFT_FAILURE_THRESHOLD
    kind: str = KIND_OPEN_ENDED
    soft_failure: bool = False
    errors: List[str] = field(default_factory=list)

    @property
    def is_verified(self) -> bool:
        return any(c.ran for c in self.checks)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "verification_score": round(self.score, 4),
            "verification_method": self.method,
            "task_kind": self.kind,
            "threshold": self.threshold,
            "soft_failure": self.soft_failure,
            "verified": self.is_verified,
            "checks": [c.as_dict() for c in self.checks],
            "errors": list(self.errors),
        }


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def _get(obj: Any, key: str, default: Any = None) -> Any:
    """Read ``key`` from a mapping or an object with attributes."""
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _set