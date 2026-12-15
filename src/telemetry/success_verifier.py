"""Multi-signal outcome verification for agent tasks.

Replaces binary "exit code == 0 means success" accounting with a graded
verdict pipeline.  Every task is scored against three independent signal
families:

1. **Contract**    - the output matches the task's declared schema and is
                    non-empty (structure + presence validation).
1. **Side effects** - the world actually changed the way it was supposed to:
                    file exists, row written, HTTP 2xx, idempotency key sent.
1. **Self-check**  - an optional lightweight rubric prompt scored 0-1 by a
                    judge (model or heuristic), used for generative work.

``verify(task, result)`` collapses those signals into a ``Verdict`` of
``SUCCESS`` / ``PARTIAL`` / ``FAILED`` plus a confidence score, persists both
onto the ``TaskRecord``, and exposes ``partial_rate`` and ``mean_confidence``
as first-class metrics.
"""

from __future__ import annotations

import enum
import json
import os
import re
import statistics
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple

__all__ = [
    "Verdict",
    "Check",
    "CheckFamily",
    "OutputContract",
    "SideEffectSpec",
    "SelfCheck",
    "VerificationPolicy",
    "Verification",
    "TaskRecord",
    "Task",
    "Verifier",
    "verify",
    "VerificationStore",
    "VerificationMetrics",
    "ContractValidator",
    "FileExistsProbe",
    "RowWrittenProbe",
    "HttpResponseProbe",
    "IdempotencyKeyPresentProbe",
    "HeuristicJudge",
    "ModelJudge",
]


# --------------------------------------------------------------------------- #
# Verdict
# --------------------------------------------------------------------------- #
class Verdict(str, enum.Enum):
    """Graded outcome of a task attempt."""

    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"

    @property
    def credit(self) -> float:
        """Normalized credit contributed to aggregate quality metrics."""
       