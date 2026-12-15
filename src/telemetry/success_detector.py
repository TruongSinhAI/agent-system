```python
"""
success_detector.py — Task success/failure classification with an independent
verification layer.

WHY THIS FILE EXISTS
--------------------
The previous classifier reported a flat 100.0% success rate with zero failures
across 7 days of runs. A perfect score over that many trials is far more likely
to indicate silent-failure detection gaps than flawless execution: the old
logic treated "no exception raised" as success, so timeouts, empty results,
partial writes, schema drift, and swallowed tool errors all collapsed into the
same bucket.

This module replaces the two-state (success/failure) classifier with a three-
state verdict model and an explicit output-contract check per task type:

  (a) Output-contract checks   — per task type: non-empty output, schema
                                validation, expected artifact existence/size.
  (b) Three-state verdict      — `success`, `failure`, `unverified`. Anything
                                that cannot be positively confirmed is
                                `unverified` and is NEVER counted as a pass.
  (c) Self-test harness        — `tests/test_success_detector.py` injects 12
                                synthetic failure modes and asserts each is
                                flagged. The same 12 modes are exercised here
                                by `run_self_test()` / `python -m success_detector`.

DESIGN RULES
------------
1. Success must be *proven*, not assumed. Absence of evidence is `unverified`.
2. Every downgrade from success records the failing check and the reason, so
   reports are auditable.
3. Contracts are declared per task type. A task type with no registered
   contract yields `unverified`, not `success`.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

__all__ = [
    "Verdict",
    "FailureMode",
    "UnverifiedReason",
    "OutputContract",
    "TaskResult",
    "CheckResult",
    "VerificationReport",
    "classify",
    "classify_many",
    "register_contract",
    "get_contract",
    "DEFAULT_CONTRACTS",
    "run_self_test",
]


# ---------------------------------------------------------------------------
# (b) Three-state verdict