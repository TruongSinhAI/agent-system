#!/usr/bin/env python3
"""Multi-dimensional outcome scorer for task executions.

Replaces the legacy binary success/failure flag with a 0-100 ``outcome_score``
computed across four axes:

1. ``step_efficiency``  = optimal_steps / actual_steps
2. ``retry_penalty``    = 1 - (retries / max_retries)
3. ``latency_rank``     = percentile rank of duration against a rolling
                          7-day histogram for the same ``task_type``
4. ``verification_pass``= 1.0 if the automated post-condition check held,
                          else 0.0 (acts as a hard cap on the composite)

Scores are persisted to ``metrics/outcomes.db`` (SQLite) and summarised with:

    metrics summarize --window 7d

"Success" is now defined as ``outcome_score >= 70`` so that a 100% headline
cannot mask slow, roundabout, or barely-passing executions.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import statistics
import sys
import time
from collections import deque
from dataclasses import dataclass, field, asdict
from typing import Any, Deque, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_DB_PATH = os.environ.get(
    "METRICS_DB_PATH", os.path.join("metrics", "outcomes.db")
)

#: Score at or above which an execution counts as successful.
SUCCESS_THRESHOLD = 70.0

#: A score in [SUCCESS_THRESHOLD, BARELY_PASSING_BAND) is flagged as
#: "barely passing" -- it clears the bar but is within the noise floor.
BARELY_PASSING_BAND = 10.0

#: Axis weights (must sum to 1.0).
WEIGHTS: Mapping[str, float] = {
    "step_efficiency": 0.30,
    "retry_penalty": 0.20,
    "latency_rank": 0.25,
    "verification_pass": 0.25,
}

#: Ceiling applied when the automated post-condition check fails, so an
#: unver