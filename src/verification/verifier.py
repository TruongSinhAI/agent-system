"""Post-task verification layer.

Runs after every task completes and **before** the success flag is set, emitting
a continuous ``quality_score`` (0-100) alongside the binary pass flag.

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

* Independent output verification layer (three checkers behind the common
  :class:`Checker` interface):

    - :class:`SchemaChecker` — validates the output against a per-task-type
      expected schema.
    - :class:`AssertionRunner` — executes whatever code/artifact the task
      produced (import test, ``--help`` flag, unit test, lint) with a 30s
      timeout.
    - :class:`SelfCritique` — a second model pass that scores the output
      0-100 against the original request and flags unmet requirements.

  The layer returns a :class:`VerificationResult`
  ``{passed: bool, score: int, failed_checks: [str]}``.

* Task status becomes one of ``success`` / ``verified`` / ``soft_fail``.  The
  score and ``failed_checks`` are appended to the task log by
  :func:`record_task_log`.

* ``--no-verify`` skips the layer entirely; ``VERIFY_STRICT=true`` promotes
  ``soft_fail`` to ``failed``.

* A task is only marked ``verified_success`` when **every hard check passes**
  **and** ``quality_score >= QUALITY_THRESHOLD`` (70).  Anything below the
  threshold is routed to the ``needs_review`` queue instead of silently
  counting as success.

* Post-execution verification gate
    Every task passes through :class:`SilentFailureGate` *before* it is marked
    successful.  Each task type registers one or more lightweight assertions
    via :func:`gate_assertion` (exit code == 0, output file exists and is
    non-empty, JSON output parses, API response contains an expected key, row
    count > 0).  When an assertion fails the task is reclassified as
    ``silent_failure`` and appended to the ``near_misses`` log by
    :class:`NearMissLog`, **with the original success flag left intact** so the
    near-miss remains attributable to the run that produced it.
    :func:`compute_metrics` reports ``near_miss_rate`` separately from
    ``success_rate``.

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
import subprocess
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
    "VerificationResult",
    "Checker",
    "SchemaChecker",
    "AssertionRunner",
    "SelfCritique",
    "record_task_log",
    "verify_strict",
    "verify_task",
    "QUALITY_THRESHOLD",
    "ASSERTION_TIMEOUT_S",
    "VERIFY_STRICT_ENV",
    "VERIFIER_VERSION",
    "GateOutcome",
    "SilentFailureGate",
    "NearMissLog",
    "gate_assertion",
    "GATE_ASSERTIONS",
    "compute_metrics",
]

# --------------------------------------------------------------------------
# constants
# --------------------------------------------------------------------------

VERIFIER_VERSION: str = "1.1.0"
QUALITY_THRESHOLD: int = 70

HARD = "hard"
SOFT = "soft"

#: Wall-clock budget for a single assertion command.
ASSERTION_TIMEOUT_S: float = 30.0

#: Env var that promotes ``soft_fail`` to ``failed``.
VERIFY_STRICT_ENV = "VERIFY_STRICT"

STATUS_SUCCESS = "success"
STATUS_VERIFIED = "verified"
STATUS_SOFT_FAIL = "soft_fail"
STATUS_NEEDS_REVIEW = "needs_review"
STATUS_FAILED = "failed"
STATUS_SILENT_FAILURE = "silent_failure"

#: Terminal statuses written back onto a :class:`TaskRecord`.
TERMINAL_STATUSES = (STATUS_SUCCESS, STATUS_VERIFIED, STATUS_SOFT_FAIL)

#: Statuses that count towards ``success_rate``.
SUCCESS_STATUSES = (STATUS_SUCCESS, STATUS_VERIFIED)

#: Env var / default path for the near-miss log.
NEAR_MISSES_LOG_ENV = "NEAR_MISSES_LOG"
NEAR_MISSES_LOG = "near_misses"


def verify_strict() -> bool:
    """True when ``VERIFY_STRICT`` promotes ``soft_fail`` to ``failed``."""
    return os.environ.get(VERIFY_STRICT_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def near_misses_path() -> Path:
    """Location of the ``near_misses`` log (JSON Lines)."""
    return Path(os.environ.get(NEAR_MISSES_LOG_ENV, "near_misses.jsonl"))


# --------------------------------------------------------------------------
# data model
# --------------------------------------------------------------------------


@dataclass
class