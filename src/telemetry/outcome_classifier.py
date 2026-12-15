"""Task outcome classification and reporting.

Replaces the binary success/fail counter with a 4-state outcome
classifier, because a reported 100.0% success rate with 0 failures
across 542 tasks is almost certainly a measurement artifact and not a
quality signal: the old criterion only asked "did the executor raise?".

Outcome classes
---------------
SUCCESS              attempts == 1, output schema valid, wall time under
                     the p95 latency for its `task_type`, token cost
                     within budget, and no human/user override
SUCCESS_WITH_REWORK  completed only after more than one attempt
DEGRADED             completed, but exceeded the p95 latency or the
                     token budget for its `task_type`
FAILED               schema-invalid output, or an explicit human/user
                     override of the recorded result

Per-task fields emitted with every classification: `attempt_count`,
`wall_time_ms`, `token_cost`, `output_schema_valid`, and `override`.

Detection rules, applied in this precedence order
-------------------------------------------------
1. `output_schema_valid` is False -> FAILED
2. `override` is set -> FAILED
3. `attempt_count > 1` -> SUCCESS_WITH_REWORK
4. `wall_time_ms >= p95(task_type)` or `token_cost > budget(task_type)`
   -> DEGRADED
5. otherwise -> SUCCESS

Persistence
-----------
Every classification is appended to `data/telemetry/outcomes.jsonl` as
one JSON object per task, carrying the five per-task fields plus the
classification and `classifier_version`. The headline success rate is
recomputed as `SUCCESS / (all classifications)`, so rework and
degradation are visible next to the headline number instead of being
folded into it.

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
#: below change so mixed-version rows in the telemetry log stay
#: distinguishable.
CLASSIFIER_VERSION = "3.0.0"

#: Append-only telemetry sink for per-task classifications.
OUTCOMES_PATH = Path("data/telemetry/outcomes.jsonl")

#: Latency/token budget used for task_types with no measured p95 baseline.
FALLBACK_P95_LATENCY_MS = 30_000
FALLBACK_TOKEN_BUDGET = 20_000

#: Keys used inside the persisted per-task payload.
FIELD_ATTEMPT_COUNT = "attempt_count"
FIELD_WALL_TIME_MS = "wall_time_ms"
FIELD_TOKEN_COST = "token_cost"
FIELD_SCHEMA_VALID = "output_schema_valid"
FIELD_OVERRIDE = "override"

#: Keys used inside the `signals` block of a persisted row.
SIGNAL_SCHEMA_INVALID = "schema_invalid"
SIGNAL_OVERRIDE = "override"
SIGNAL_ATTEMPTS = "attempts"
SIGNAL_LATENCY_P95_EXCEEDED = "latency_p95_exceeded"
SIGNAL_TOKEN_BUDGET_EXCEEDED = "token_budget_exceeded"


class Outcome(enum.Enum):
    """The 4-level outcome taxonomy reported per task."""

    SUCCESS = "SUCCESS"
    SUCCESS_WITH_REWORK = "SUCCESS_WITH_REWORK"
    DEGRADED = "DEGRADED"
    FAILED = "FAILED"

    @property
    def completed(self) -> bool:
        """True for every class that produced usable output."""
        return self is not Outcome.FAILED

    @property
    def counts_as_success(self) -> bool:
        """True only for the class the headline success rate divides by."""
        return self is Outcome.SUCCESS

    @property
    def is_degradation(self) -> bool:
        """True for classes that are not clean single-attempt successes."""
        return self in (
            Outcome.DEGRADED,
            Outcome.SUCCESS_WITH_REWORK,
            Outcome.FAILED,
        )

    @classmethod
    def parse(cls, value: str) -> "Outcome":
        return cls(str(value).strip().upper())


@dataclass(frozen=True)
class TaskRecord:
    """Raw per-task telemetry handed to the classifier."""

    task_id: str
    task_type: str
    attempt_count: int = 1
    wall_time_ms: float = 0.0
    token_cost: int = 0
    output_schema_valid: bool = True
    override: bool = False


@dataclass(frozen=True)
class Classification:
    """One classified task, ready to be persisted."""

    task_id: str
    task_type: str
    classification: Outcome
    attempt_count: int
    wall_time_ms: float
    token_cost: int
    output_schema_valid: bool
    override: bool
    signals: Mapping[str, Any] = field(default_factory=dict)
    classifier_version: str = CLASSIFIER_VERSION

    def to_json(self) -> str:
        return json.dumps(
            {
                "task_id": self.task_id,
                "task_type": self.task_type,
                "classification": self.classification.value,
                FIELD_ATTEMPT_COUNT: self.attempt_count,
                FIELD_WALL_TIME_MS: self.wall_time_ms,
                FIELD_TOKEN_COST: self.token_cost,
                FIELD_SCHEMA_VALID: self.output_schema_valid,
                FIELD_OVERRIDE: self.override,
                "signals": dict(self.signals),
                "classifier_version": self.classifier_version,
            },
            sort_keys=True,
        )


def p95_latency_ms(task_type: str, baselines: Mapping[str, float] | None = None) -> float:
    """Measured p95 wall time for `task_type`, or the fallback budget."""
    if baselines and task_type in baselines:
        return float(baselines[task_type])
    return float(FALLBACK_P95_LATENCY_MS)


def token_budget(task_type: str, budgets: Mapping[str, int] | None = None) -> int:
    """Token budget for `task_type`, or the fallback budget."""
    if budgets and task_type in budgets:
        return int(budgets[task_type])
    return int(FALLBACK_TOKEN_BUDGET)


def classify(
    record: TaskRecord,
    *,
    latencies: Mapping[str, float] | None = None,
    budgets: Mapping[str, int] | None = None,
) -> Classification:
    """Apply the precedence rules above to one task record."""
    signals: dict[str, Any] = {
        FIELD_ATTEMPT_COUNT: record.attempt_count,
        FIELD_WALL_TIME_MS: record.wall_time_ms,
        FIELD_TOKEN_COST: record.token_cost,
        FIELD_SCHEMA_VALID: record.output_schema_valid,
        FIELD_OVERRIDE: record.override,
    }

    if not record.output_schema_valid:
        signals[SIGNAL_SCHEMA_INVALID] = True
        outcome = Outcome.FAILED
    elif record.override:
        signals[SIGNAL_OVERRIDE] = True