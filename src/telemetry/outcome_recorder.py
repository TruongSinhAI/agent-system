```python
"""Instrumented task completion path with falsifiable outcome recording.

Replaces the previous single-boolean "success" accounting (which produced an
unfalsifiable "100.0% success rate") with an explicit outcome triple
``(status, duration_ms, verification_method)`` recorded for *every* task, plus a
``success_definition`` field describing what "done" was claimed to mean.

Key behaviours
--------------
1. ``verify_postcondition()`` runs after each task and returns one of
   ``'verified' | 'assumed' | 'unverified'`` (or ``'none'`` when no verification
   was attempted at all).
2. Records with ``status='success'`` and ``verification_method='none'`` are
   **rejected** unless ``--trust`` is passed. Rejected records are retained in
   the ledger (flagged ``rejected=True``) and excluded from the success rate so
   the metric cannot be inflated by unverified claims.
3. ``silent_degradation`` counts tasks that returned success while producing
   zero observable side effects (no files written, no API calls, empty output).
   These are surfaced as a distinct degradation signal rather than as success.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

# --------------------------------------------------------------------------- #
# Vocabulary
# --------------------------------------------------------------------------- #

VERIFIED = "verified"
ASSUMED = "assumed"
UNVERIFIED = "unverified"
NONE = "none"

#: Values ``verify_postcondition()`` may return.
VERIFICATION_METHODS = (VERIFIED, ASSUMED, UNVERIFIED, NONE)

SUCCESS = "success"
FAILURE = "failure"
SKIPPED = "skipped"
REJECTED = "rejected"

STATUSES = (SUCCESS, FAILURE, SKIPPED, REJECTED)

#: Verification results that constitute positive evidence of completion.
POSITIVE_EVIDENCE = (VERIFIED,)

# --------------------------------------------------------------------------- #
# Success definition
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class SuccessDefinition:
    """What a task claims "done" means, and how that claim may be