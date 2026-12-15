"""Failure detection for task/agent runs.

Two independent counters are maintained:

* **hard failures** -- the run raised, crashed, or was killed.  These are
  unambiguous: an exception was observed.
* **soft failures** -- the run *looked* successful (no exception, a result was
  returned) but one or more verification signals fired.  Historically these
  were counted as successes and silently inflated the reported success rate.

Soft-failure signals implemented here
-------------------------------------
1. ``output_validation_failure``  -- task returned without matching its
   declared schema / output contract.
2. ``retry_without_error``        -- more than one attempt logged for the same
   ``task_id`` even though no exception was ever raised.
3. ``low_confidence_completion``  -- model self-report or heuristic scorer
   below the configured threshold.
4. ``degenerate_output``          -- empty, truncated, or near-duplicate of a
   previous response.

Output-verifier stage
---------------------
Every run that reports "success" is routed through :class:`OutputVerifier`
*before* it is counted as a success.  The verifier checks:

(a) the output parses / validates against the task's declared schema,
(b) no tool call returned an error or an empty payload,
(c) the executor did not short-circuit to a default / empty response.

A run that passes all three checks is a *verified* success.  A run that fails
any check is counted in the new ``unverified_success`` counter and the
mismatch is appended to a review queue (:class:`ReviewQueue`) for later
triage.  ``success_rate`` therefore splits into ``verified_success_rate`` and
``unverified_success_rate``.

Canary
------
:class:`CanaryMonitor` injects one intentionally-failing synthetic task per
hour and asserts that the failure classifier catches it.  A miss raises
:class:`CanaryMissed`, which means the detector itself has regressed.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Deque, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple


# --------------------------------------------------------------------------- #
# Signals
# --------------------------------------------------------------------------- #
class FailureSignal(str, Enum):
    HARD = "hard_failure"

    # soft signals
    OUTPUT_VALIDATION = "output_validation_failure"
    RETRY_WITHOUT_ERROR = "retry_without_error"
    LOW_CONFIDENCE = "low_confidence_completion"
    DEGENERATE_OUTPUT = "degenerate_output"

    # output-verifier signals
    SCHEMA_MISMATCH = "schema_mismatch"
    TOOL_ERROR = "tool_call_error"
    TOOL_EMPTY_PAYLOAD = "tool_call_empty_payload"
    SHORT_CIRCUIT = "short_circuit_default"

    # bookkeeping
    UNVERIFIED = "unverified_success"


SOFT_SIGNALS: Tuple[FailureSignal, ...] = (
    FailureSignal.OUTPUT_VALIDATION,
    FailureSignal