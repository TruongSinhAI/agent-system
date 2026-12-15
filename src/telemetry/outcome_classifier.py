"""Task outcome classification and reporting.

Replaces the previous boolean `success` field on task records with a
multi-class outcome taxonomy so that a reported 100% success rate can be
audited rather than assumed.

Outcome classes
---------------
clean_success      first attempt, no warnings, no coercion, no fallbacks
degraded_success   completed, but via fallback path / schema coercion /
                   timeout retry / empty result
recovered          failed, then succeeded after retry
partial            some subtasks completed, others did not
failure            did not complete
unverified         completed, but no outcome assertion was declared

Success is no longer inferred from "the executor did not raise". A task may
only be reported in a success class when its `OutcomeAssertion` proves all
three of:

  (a) the terminal step returned a defined exit code of 0,
  (b) the declared output artifact exists and passes schema validation,
  (c) no error-level log lines were emitted during the run.

Tasks that ran without any declared assertion are reported as `unverified`
rather than being silently counted as successes. The share of unverified
tasks is surfaced as the `silent_failure_risk` metric
(`count(unverified) / total`); a WARNING is logged whenever that ratio
exceeds `SILENT_FAILURE_RISK_THRESHOLD`.

Every task record also carries `attempts`, `total_latency_ms`,
`tokens_used`, `fallbacks_triggered`, and a `near_miss` flag for tasks that
logged a WARNING or coerced a type.
"""

from __future__ import annotations

import enum
import logging
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

logger = logging.getLogger(__name__)

#: Ratio of unverified tasks above which a warning is logged.
SILENT_FAILURE_RISK_THRESHOLD = 0.1


class TaskOutcome(enum.Enum):
    """Outcome taxonomy for a single task."""

    CLEAN_SUCCESS = "clean_success"
    DEGRADED_SUCCESS = "degraded_success"
    RECOVERED = "recovered"
    PARTIAL = "partial"
    FAILURE = "failure"
    UNVERIFIED = "unverified"

    @property
    def is_completed(self) ->