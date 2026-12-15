```python
"""Post-task quality validation for the task runner.

This module implements a *post-task validator*: it runs after every
successfully completed task and scores the produced output against a small
set of heuristic quality checks.  Nothing in here blocks task execution --
the validator is strictly observational and only enriches the run log.

Checks performed
----------------
1. **empty / short output detection**
2. **expected-artifact existence** -- files written, rows returned,
   HTTP 200 + non-null body
3. **schema / parse validation** for structured outputs
4. **duplicate-output detection** against the last ``N`` (default 20) tasks;
   an identical output hash usually means the task was a no-op
5. **latency / token outliers** -- more than ``3x`` the moving average

For every task the validator emits a ``quality_score`` in ``[0, 1]`` and a
``suspect`` boolean, appended to the run log at ``data/runs.jsonl``.

The status CLI exposes aggregate counts through a new ``--quality`` flag::

    python -m task_runner status --quality

Public API
----------
``QualityValidator``      stateful, per-stream validator
``QualityVerdict``        immutable result of one validation pass
``TaskOutcome``           the raw material a task hands to the validator
``record_task()``         validate + append a run-log line (main entry point)
``quality_summary()``     aggregate counts used by ``status --quality``
``add_quality_argument``  argparse helper for the status CLI
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import statistics
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Dict, Iterable, List, Mapping, Optional, Sequence

__all__ = [
    "CHECK_EMPTY",
    "CHECK_LENGTH",
    "CHECK_ARTIFACT",
    "CHECK_SCHEMA",
    "CHECK_DUPLICATE",
    "CHECK_OUTLIER",
    "QualityVerdict",
    "TaskOutcome",
    "QualityValidator",
    "RunLog",
    "record_task",
    "quality_summary",
    "format_quality_report",
    "add_quality_argument",
    "DEFAULT_RUN_LOG",
]

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_RUN_LOG = Path("data") / "runs.jsonl"

#: Number of previous tasks kept for duplicate-output detection.
DUPLICATE_WINDOW = 20
#: Number of previous tasks used for the latency / token moving average.
OUTLIER_WINDOW = 20
#: A task is an outlier when it exceeds ``K`` times the moving average.
OUTLIER_MULTIPLIER = 3.0
#: Outputs shorter than this (in characters) are considered "short".
MIN_OUTPUT_CHARS = 24
#: A structured output that fails schema validation is a hard failure.
SCHEMA_REQUIRED_KEYS: Mapping[str, Sequence[str]] = {}

CHECK_EMPTY = "empty_output"
CHECK_LENGTH = "short_output"
CHECK_ARTIFACT = "expected_artifact"
CHECK_SCHEMA = "schema_valid"
CHECK_DUPLICATE = "not_duplicate"
CHECK_OUTLIER = "no_outlier"

#: Hard failures flip ``suspect`` regardless of the weighted score.
HARD_CHECKS = frozenset({CHECK_EMPTY, CHECK_ARTIFACT, CHECK_SCHEMA, CHECK_DUPLICATE})

#: Weights for the weighted average that produces ``quality_score``.
CHECK_WEIGHTS: Mapping[str, float] = {
    CHECK_EMPTY: 0.15,
    CHECK_LENGTH: 0.10,
    CHECK_ARTIFACT: 0.30,
    CHECK_SCHEMA: 0.20,
    CHECK_DUPLICATE: 0.15,
    CHECK_OUTLIER: 0.10,
}

#: ``quality_score`` below this is suspect even without a hard failure.
SUSPECT_SCORE_THRESHOLD = 0.5


# --------------------------------------------------------------------------- #
# Result containers
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CheckResult:
    """Outcome of a single heuristic check."""

    name: str
    #: ``passed`` / ``failed`` / ``skipped`` / ``warning``
    status: str
    #: Normalised contribution in ``[0, 1]``.
    score: float
    weight: float
    hard: bool
    detail: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "score": round(self.score, 4),
            "weight": self.weight,
            "hard": self.hard,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class QualityVerdict:
    """Everything the validator decided about one task."""

    task_id: str
    quality_score: float
    suspect: bool
    checks: List[CheckResult] = field(default_factory=list)
    reasons: List[str] = field(default_factory=list)
    output_hash: str = ""
    metrics: Dict[str, float] = field(default_factory=dict)

    @property
    def failed(self) -> List[str]:
        return [c.name for c in self.checks if c.status == "failed"]

    def as_dict(self) -> Dict[str, Any]:
        return {
            "quality_score": round(self.quality_score, 4),
            "suspect": self.suspect,
            "checks": [c.as_dict() for c in self.checks],
            "reasons": list(self.reasons),
            "output_hash": self.output_hash,
           