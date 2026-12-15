```python
"""Multi-dimensional outcome scoring for task execution.

The legacy success signal was binary ("did the task return without an
exception?"), which produced a misleading 100% success rate across 291 tasks
while the knowledge base stayed empty. This module replaces that signal with a
multi-dimensional outcome record:

    * latency_ms
    * cost (tokens / money)
    * retries (explicit retry_count)
    * validator_passed   -- required output fields / validators
    * soft_failure       -- same task_type re-requested within 10 minutes
    * downstream_used    -- a later task consumed this task's output
    * rubric_score       -- 0-5 composite of the above

Records are persisted to an ``outcomes`` table:

    outcomes(task_id, task_type, ts, latency_ms, cost, retries,
             validator_passed, soft_failure, rubric_score)

plus a small auxiliary table for the downstream-consumption graph, which is
needed to answer "did anything ever read this output?".
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

__all__ = [
    "OutcomeRecord",
    "OutcomeScorer",
    "Validator",
    "SOFT_FAILURE_WINDOW_S",
    "RUBRIC_MAX",
]

#: A re-request of the same task_type inside this window is treated as an
#: implicit retry, i.e. a soft failure: the first attempt "succeeded" but did
#: not produce something the caller could actually use.
SOFT_FAILURE_WINDOW_S = 600.0  # 10 minutes

RUBRIC_MAX = 5.0

# Rubric weights (must sum to RUBRIC_MAX).
W_VALIDATOR = 2.0
W_NO_SOFT_FAILURE = 2.0
W_DOWNSTREAM = 1.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS outcomes (
    task_id          TEXT    NOT NULL,
    task_type        TEXT    NOT NULL,
    ts               REAL    NOT NULL,
    latency_ms       INTEGER NOT NULL,
    cost             REAL    NOT NULL DEFAULT 0,
    retries          INTEGER NOT NULL DEFAULT 0,
    validator_passed INTEGER NOT NULL DEFAULT 0,
    soft_failure     INTEGER NOT NULL DEFAULT 0,
    rubric_score     REAL    NOT NULL DEFAULT 0,
    PRIMARY KEY (task_id, ts)
);

CREATE INDEX IF NOT EXISTS idx_outcomes_type_ts
    ON outcomes (task_type, ts);

CREATE TABLE IF NOT EXISTS outcome_consumers (
    task_id      TEXT NOT NULL,
    consumer_id  TEXT NOT NULL,
    ts           REAL NOT NULL,
    PRIMARY KEY (task_id, consumer_id)
);

CREATE INDEX IF NOT EXISTS idx_outcome_consumers_task
    ON outcome_consumers (task_id);
"""


Validator = Callable[[Mapping[str, Any]], bool]


@dataclass
class OutcomeRecord:
    """One scored task execution."""

    task_id: str
    task_type: str
    ts: float
    latency_ms: int
    cost: float
    retries: int
    validator_passed: bool
    soft_failure: bool
    downstream_used: bool
    rubric_score: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)

    def as_row(self) -> tuple:
        return (
            self.task_id,
            self.task_type,
            float(self.ts),
            int(self.latency_ms),
            float(self.cost),
            int(self.retries),
            int(bool(self.validator_passed)),
            int(bool(self.soft_failure)),
            float(self.rubric_score),
        )


def _default_validators() -> Dict[str, List[Validator]]:
    """Validators shipped out of the box.

    ``required_fields`` checks that every field named in the task's
    ``required_fields`` list is present and non-empty.
    """

    def required_fields(output: Mapping[str, Any]) -> bool:
        required = output.get("required_fields") or []
        payload = output.get("output")
        if not isinstance(payload, Mapping):
            return False
        for name in required:
            value = payload.get(name)
            if value is None:
                return False
            if isinstance(value, (str, list, dict, tuple)) and len(value) == 0:
                return False
        return True

    def non_empty_text(output: Mapping[str, Any]) -> bool:
        text = output.get("text") or output.get("content") or ""
        return bool(str(text).strip())

    return {"required_fields": [required_fields], "text": [non_empty_text]}


class OutcomeScorer:
    """Scores task executions and persists them to the ``outcomes`` table."""

    def __init__(
        self,
        db_path: str = "outcomes.db",
        conn: Optional[sqlite3.Connection] = None,
        validators: Optional[Mapping[str, Sequence[Validator]]] = None,
        soft_failure_window_s: float = SOFT_FAILURE_WINDOW_S,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.db_path = db_path
        self._owns_conn = conn is None
        self.conn = conn or sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

        self.soft_failure_window_s = float(soft_failure_window_s)
        self._now = now
        self.validators: Dict[str, List[Validator]] = {
            k: list(v) for k, v in (_default_validators() if validators is None else validators).items()
        }
        # task_type -> last completion ts, used for soft-failure detection.
        self._last_seen: Dict[str, float] = {}

    # ------------------------------------------------------------------
    # validator registration
    # ------------------------------------------------------------------
    def register_validator(self, task_type: str, validator: Validator) -> None:
        self.validators.setdefault(task_type, []).append(validator)

    # ------------------------------------------------------------------
    # scoring
    # ------------------------------------------------------------------
    def check_validators(self, task_type: str, output: Mapping[str, Any]) -> bool:
        """Return True if every registered validator passes for ``output``."""
        checks = list(self.validators.get(task_type, ()))
        checks.extend(self.validators.get("*", ()))
        if not checks:
            # No validator registered: fall back to a structural sanity check
            # so that "returned without exception" is not treated as success.
            return bool(output) and "error" not in output
        return all(bool(check(output)) for check in checks)

    def detect_soft_failure(self, task_type: str, ts: float) -> bool:
        """True if ``task_type`` completed recently enough to look like a retry."""
        last = self._last_seen.get(task_type)
        if last is None:
            return False
        delta = ts - last
        return 0.0 <= delta < self.soft_failure_window_s

    def score_rubric(
        self,
        validator_passed: bool,
        soft_failure: bool,
        downstream_used: bool,
    )