```python
"""Three-tier task verification for the evaluation harness.

Tier model
----------
Each task run produces three recorded fields:

``exit_ok``        the task process returned 0
``assertion_ok``   a task-declared postcondition was checked and passed
``unverified``     no signal of either kind was available

The headline success rate is computed **only** over tasks carrying an
``assertion_ok`` signal (i.e. tasks for which a postcondition was declared
and actually evaluated).  Exit-code-only successes are reported separately
as a secondary metric and never inflate the headline number.

``verification_coverage`` = tasks with an evaluated assertion / all tasks.
When it drops below ``COVERAGE_WARN_THRESHOLD`` (80%) a warning is emitted.

Tasks landing in ``unverified`` are routed to a weekly review queue instead
of being silently counted as successes.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import warnings
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

log = logging.getLogger(__name__)

COVERAGE_WARN_THRESHOLD = 0.80
DEFAULT_REVIEW_QUEUE_PATH = os.environ.get("EVAL_REVIEW_QUEUE", "review_queue/weekly.jsonl")


# --------------------------------------------------------------------------
# Tiers
# --------------------------------------------------------------------------

class Tier(str, Enum):
    """Coarse classification derived from the three recorded fields."""

    ASSERTION_OK = "assertion_ok"
    ASSERTION_FAILED = "assertion_failed"
    EXIT_OK = "exit_ok"
    UNVERIFIED = "unverified"


# --------------------------------------------------------------------------
# Task / run records
# --------------------------------------------------------------------------

@dataclass
class TaskSpec:
    """A task as declared by the suite.

    ``postcondition`` is the task-declared assertion, or ``None`` if the task
    author did not declare one.  Supported shapes are documented on
    :func:`check_postcondition`.
    """

    task_id: str
    postcondition: Optional[Mapping[str, Any]] = None
    suite: str = "default"
    tags: Sequence[str] = field(default_factory