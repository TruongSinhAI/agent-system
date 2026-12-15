```python
#!/usr/bin/env python3
"""Independent post-task verification layer.

The executing agent's own claim of success is no longer trusted.  Every task
result is re-checked by a separate code path that runs three classes of check:

  1. structural  - required outputs / artifacts exist and parse
                   (JSON-schema validation for structured tasks,
                    non-empty readable file for file tasks,
                    HTTP 2xx + parseable body for fetch tasks)
  2. semantic    - a cheap secondary model call scores
                   "does this result satisfy the task instruction?" on 0-100;
                   the score is stored as ``confidence``
  3. invariant   - task-type-specific assertions
                   (code tasks must pass lint/tests,
                    search tasks must return >= 1 citation, ...)

Each task is then labelled:

  * ``verified_success``   - every executed check passed
  * ``unverified_success`` - nothing failed, but a check could not be executed
                             (no scorer available, no invariants defined)
  * ``silent_failure``     - an executed check failed while the agent claimed
                             success (this is the label the old
                             ``success_rate`` metric was hiding)

The headline metric is therefore ``verified_success_rate``, not ``success_rate``.
``success_rate`` is still reported, but only as the self-reported number it is.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

__all__ = [
    "TaskType",
    "Task",
    "TaskResult",
    "CheckStatus",
    "CheckName",
    "CheckResult",
    "Verdict",
    "Verifier",
    "verify",
    "evaluate_batch",
    "VERIFIED_SUCCESS",
    "UNVERIFIED_SUCCESS",
    "SILENT_FAILURE",
]

VERIFIED_SUCCESS = "verified_success"
UNVERIFIED_SUCCESS = "unverified_success"
SILENT_FAILURE = "silent_failure"

LABELS = (VERIFIED_SUCCESS, UNVERIFIED_SUCCESS, SILENT_FAILURE)


# --------------------------------------------------------------------------- #
# Task / result model
# --------------------------------------------------------------------------- #
class TaskType