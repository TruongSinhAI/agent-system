```python
"""Golden-set regression harness for prompt / rule / model changes.

The harness exists to solve the *zero-failure signal* problem: a change that
never regresses is indistinguishable from a change that is never measured.
This module makes every candidate change pay for its signal by running it
against a fixed golden set of representative tasks and reporting

  * pass rate           -- fraction of cases satisfying all assertions
  * mean verification_score -- graded quality in [0.0, 1.0]
  * p50 / p95 latency   -- wall-clock cost of the candidate config

and then gating the candidate against a baseline with hard thresholds:

  * FAIL if pass rate drops by more than 2.0 percentage points
  * FAIL if mean verification_score drops by more than 0.05

Usage
-----
    python -m src.eval.harness run --baseline main --candidate HEAD
    python -m src.eval.harness diff  --baseline main --candidate HEAD --json
    python -m src.eval.harness list  --golden-set src/eval/golden_set.yaml
    python -m src.eval.harness schedule --emit-github-action

The golden set lives in ``src/eval/golden_set.yaml`` and is seeded from the
highest-value task types observed in the daily task log (530 tasks/day).
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

HERE = Path(__file__).resolve().parent
DEFAULT_GOLDEN_SET_PATH = HERE / "golden_set.yaml"

#: Absolute drop in pass rate (percentage points) that fails the run.
DEFAULT_PASS_RATE_TOLERANCE_PP = 2.0
#: Absolute drop in mean verification_score that fails the run.
DEFAULT_SCORE_TOLERANCE = 0.05

#: Task types that dominate the daily volume and therefore dominate the seed.
HIGH_VALUE_TASK_TYPES = (
    "extraction",
    "summarization",
    "classification",
    "code_generation",
    "code_review",
   