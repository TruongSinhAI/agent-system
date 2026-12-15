"""Task outcome classification and reporting.

Replaces the previous boolean `success` field on task records with a
5-class outcome classifier, because a reported 100.0% success rate with 0
failures across 542 tasks is almost certainly a measurement artifact and
not a quality signal: the old criterion only asked "did the executor
raise?".

Outcome classes
---------------
SUCCESS              completed once, artifact present and non-empty,
                     within the p95 latency and token budget for its
                     `task_type`, and not rejected downstream
SUCCESS_WITH_REWORK  completed, but only after more than one attempt
DEGRADED             completed, but exceeded the p95 latency or the
                     token budget for its `task_type`
SILENT_FAILURE       task count > 0 but the output artifact is missing
                     or empty -- the worst case, since the old boolean
                     flag recorded this as a success
FAILED               completed locally but a downstream consumer (the
                     next task, the user, or a test) rejected or
                     reverted the output

Detection rules, applied in this precedence order
-------------------------------------------------
1. `task_count > 0` and the output artifact is missing or empty
   -> SILENT_FAILURE
2. a downstream consumer rejected or reverted the output -> FAILED
3. the task was retried more than once -> SUCCESS_WITH_REWORK
4. the task completed but exceeded p95 latency or the token budget
   for its `task_type` -> DEGRADED
5. otherwise -> SUCCESS

Persistence
-----------
Every classification is written to `runs.db` in the `task_outcomes`
table with columns `task_id`, `classification`, `signals_json`, and
`classifier_version`. The headline success rate is recomputed as
`SUCCESS / (all classifications)`, so rework and degradation are visible
next to the headline number instead of being folded into it.

Success is no longer inferred from "the executor did not raise".
"""

from __future__ import annotations

import enum
import json
import logging
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

logger = logging.getLogger(__name__)

#: Version stamped on every persisted classification; bump when the rules
#: below change so mixed-version rows in `runs.db` stay distinguishable.
CLASSIFIER_VERSION = "2.0.0"

#: SQLite sink for per-task classifications.
RUNS_DB_PATH = Path("runs.db")

#: Table holding one row per classified task.
OUTCOME_TABLE = "task_outcomes"

#: Append-only sink for DEGRADED and SILENT_FAILURE rows, for triage.
DEGRADATION_LOG_PATH = Path("logs/degradations.jsonl")

#: Latency/token budget used for task_types with no measured p95 baseline.
FALLBACK_P95_LATENCY_S = 30.0
FALLBACK_P95_TOKENS = 20_000

#: Keys used inside `signals_json`.
SIGNAL_ARTIFACT_MISSING = "artifact_missing"
SIGNAL_ARTIFACT_EMPTY = "artifact_empty"
SIGNAL_DOWNSTREAM_REJECTED = "downstream_rejected"
SIGNAL_ATTEMPTS = "attempts"
SIGNAL_LATENCY_P95_EXCEEDED = "latency_p95_exceeded"
SIGNAL_TOKEN_BUDGET_EXCEEDED = "token_budget_exceeded"


class Outcome(enum.Enum):
    """The 5-level outcome taxonomy reported per task."""

    SUCCESS = "SUCCESS"
    SUCCESS_WITH_REWORK = "SUCCESS_WITH_REWORK"
    DEGRADED = "DEGRADED"
    SILENT_FAILURE = "SILENT_FAILURE"
    FAILED = "FAILED"

    @property
    def completed(self) -> bool:
        """True for every class that produced output somewhere."""
        return self is not Outcome.FAILED and self is not Outcome.SILENT_FAILURE

    @property
    def counts_as_success(self) -> bool:
        """True only for the class the headline success rate divides by."""
        return self is Outcome.SUCCESS

    @property
    def is_degradation(self) -> bool:
        """True for classes mirrored into the degradation log."""
        return self in (Outcome.DEGRADED, Outcome.SILENT_FAILURE)

    @classmethod
    def parse(cls, value: str) -> "Outcome":
        return cls(str(value).strip().upper())