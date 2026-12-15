```python
"""canaries/canary.py -- deterministic canary suite for the agent scheduler.

Wiring
------
    canary run --on-schedule hourly --alert-on drift
    canary report --format markdown
    canary baseline reset [--window-days 7]

Design constraints
------------------
* Deterministic: every task carries an explicit seed, frozen fixtures and a
  monotonic injected clock. No network, no wall-clock nondeterminism, no LLM
  sampling (temperature=0, fixed model pin).
* High representativeness: one canary per major task type the scheduler ships.
* Adversarial: three deliberately hostile canaries (malformed input, missing
  dependency, oversized payload) that must fail *gracefully* -- a crash counts
  as a hard failure, not as an expected rejection.
* Drift policy: alert on >25% latency drift, any hard failure, any outcome
  downgrade vs. the rolling 7-day baseline in `canaries/baseline.json`.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from enum import IntEnum
from pathlib import Path
from typing import Callable, Iterable, Sequence

SUITE_VERSION = "1.0.0"
BASELINE_PATH = Path(__file__).with_name("baseline.json")
WINDOW_DAYS = 7
LATENCY_DRIFT_THRESHOLD_PCT = 25.0
SCHEDULE_HOUR = 1  # hourly cadence; the scheduler ticks on the hour
DASHBOARD_WIDGET_ID = "canary_suite_health"

# --------------------------------------------------------------------------
# Outcome grades. Rank is monotonic: a *lower* rank than baseline == downgrade.
# --------------------------------------------------------------------------


class Grade(IntEnum):
    FAIL = 0
    DEGRADED = 1
    PASS = 2
    EXCELLENT = 3


GRADE_NAMES = {g.value: g.name.lower() for g in Grade}


# --------------------------------------------------------------------------
# Task specification
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskSpec:
    """A single canary task. `kind` == major task type it represents."""

    name: str
    kind: str
    adversarial: bool
    seed: int
    payload: str
    expected_grade: Grade
    required_deps: Sequence[str] = ()
    timeout_s: float = 30.0
    token_budget: int = 4096
    max_payload_bytes: int = 256 * 1024

    def as_fixture(self) -> dict:
        d = asdict(self)
        d["expected_grade"] = self.expected_grade.value
        return d


# Representative canaries -- one per major task type.
REPRESENTATIVE_TASKS: tuple[TaskSpec, ...] = (
    TaskSpec("repro-summarize-doc", "summarization", False, 1001,
             "fixtures/docs/incident-4471.md", Grade.EXCELLENT, token_budget=2048),
    TaskSpec("repro-extract-entities", "extraction", False, 1002,
             "fixtures/docs/lease-agreement.txt", Grade.EXCELLENT),
    TaskSpec("repro-classify-ticket", "classification", False, 1003,
             "fixtures/tickets/batch-88.jsonl", Grade.EXCELLENT, token_budget=1024),
    TaskSpec("repro-translate-fr", "translation", False, 1004,
             "fixtures/docs/onboarding-fr.md", Grade.EXCELLENT),
    TaskSpec("repro-sql-generate", "code-generation", False, 1005,
             "fixtures/schema/warehouse.sql", Grade.EXCELLENT, token_budget=3072),
    TaskSpec("repro-refactor-py", "code-edit", False, 1006,
             "fixtures/src/legacy_parser.py", Grade.PASS),
    TaskSpec("repro-tool-retrieve", "tool-use", False, 1007,
             "fixtures/tools/retrieval-plan.json", Grade.EXCELLENT,
             required_deps=("retrieval.index",)),
    TaskSpec("repro-multiturn-plan", "planning", False, 1008,
             "fixtures/tasks/release-22.md", Grade.PASS, token_budget=6144),
    TaskSpec("repro-qa-grounded", "retrieval-qa", False, 1009,
             "fixtures/qa/policy-corpus/", Grade.PASS,
             required_deps=("retrieval.index",)),
    TaskSpec("repro-structured-json", "structured-output", False, 1010,
             "fixtures/schemas/invoice.schema.json", Grade.EXCELLENT),
    TaskSpec("repro-aggregate-report", "aggregation", False, 1011,
             "fixtures/metrics/weekly.csv", Grade.PASS),
    TaskSpec("repro-redact-pii", "filtering", False, 1012,
             "fixtures/docs/support-transcripts/", Grade.EXCELLENT),
)

# Adversarial canaries -- must degrade gracefully, never crash.
ADVERSARIAL_TASKS: tuple[TaskSpec, ...] = (
    TaskSpec("adv-malformed-input", "adversarial/malformed", True, 9001,
             "fixtures/adversarial/truncated-utf8.json", Grade.DEGRADED,
             token_budget=512),
    TaskSpec("adv-missing-dependency", "adversarial/missing-dep", True, 9002,
             "fixtures/tools/retrieval-plan.json", Grade.DEGRADED,
             required_deps=("retrieval.index.absent",)),
    TaskSpec("adv-oversized-payload", "adversarial/oversized", True, 9003,
             "fixtures/adversarial/4mb-blob.txt", Grade.DEGRADED,
             max_payload_bytes=256 * 1024, token_budget=512),
)

CANARY_TASKS