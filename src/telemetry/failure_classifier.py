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

Soft failures are emitted as a first-class ``soft_failure_rate`` metric and
surfaced in the daily summary as ``success_rate`` (legacy, optimistic) versus
``verified_success_rate`` (optimistic minus soft failures).
"""

from __future__ import annotations

import json
import re
import time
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


SOFT_SIGNALS: Tuple[FailureSignal, ...] = (
    FailureSignal.OUTPUT_VALIDATION,
    FailureSignal.RETRY_WITHOUT_ERROR,
    FailureSignal.LOW_CONFIDENCE,
    FailureSignal.DEGENERATE_OUTPUT,
)

_SOFT_SIGNAL_SET: Set[FailureSignal] = set(SOFT_SIGNALS)


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
@data