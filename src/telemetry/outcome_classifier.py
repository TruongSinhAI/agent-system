"""Task outcome classification and reporting.

Replaces the previous boolean `success` field on task records with a
5-level outcome taxonomy so that a reported 100.0% success rate with 0
failures over 7 days is read for what it is: a signal that the success
criterion is binary and under-specified, not a signal that the system is
perfect.

Outcome classes
---------------
SUCCESS_CLEAN        first attempt, no warnings, no coercion, no fallbacks,
                     within the p95 latency and token budget for its type
SUCCESS_WITH_RETRY   completed, but only after retrying a failed attempt
SUCCESS_DEGRADED     completed, but via fallback path / timeout / empty
                     result / schema coercion, or over the p95 latency or
                     token budget
PARTIAL              some subtasks completed, others did not
FAILURE              did not complete

All five levels are persisted to the metrics store. The headline
`success_rate` keeps counting every class that completed, while
`effective_success_rate` counts SUCCESS_CLEAN only, so the cost of the
retried and degraded paths is visible next to the headline number.

Degradation rule
----------------
Any task whose latency exceeds 2x the p95 latency for its `task_type`, or
whose token cost exceeds 3x the p95 token cost for that `task_type`, is
auto-classified SUCCESS_DEGRADED and appended to `logs/degradations.jsonl`.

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

#: Latency over this multiple of the task_type p95 is auto-degraded.
LATENCY_P95_MULTIPLIER = 2.0

#: Token cost over this multiple of the task_type p95 is auto-degraded.
TOKEN_P95_MULTIPLIER = 3.0

#: Append-only sink for auto-classified degradations.
DEGRADATION_LOG_PATH = Path("logs/degradations.jsonl")

#: Fallback budget used for task_types with no measured p95 baseline.
