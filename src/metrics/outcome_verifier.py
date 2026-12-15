```python
"""Independent outcome verification for task runs.

This module makes "success" a *measured* property of a run instead of a claim
produced by the executor that performed the work.  A :class:`VerificationStage`
runs **after** task completion and combines three independent signals:

(a) rule-based post-conditions per task type (file exists and parses, HTTP 2xx,
    non-empty valid JSON, schema validation);
(b) an optional LLM-judge rubric that scores task-goal fulfilment on a 1-5
    scale, with the rubric stored in ``config/verification_rubrics.yaml``;
(c) a self-consistency check that re-runs deterministic tasks and compares the
    resulting outputs.

The combined verdict is one of ``verified_success``, ``unverified``,
``degraded`` or ``failed``, is persisted to ``metrics/outcomes.parquet`` and can
be inspected with the CLI command::

    metrics audit --window 7d

which prints the verified-success rate, the judge score distribution and a drift
report versus the trailing 7-day baseline.

The stage is intentionally dependency-light: ``pyyaml`` is used for rubrics when
available (a minimal fallback parser is bundled), and ``pyarrow``/``pandas`` are
used for parquet when available (CSV fallback otherwise).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import re
import statistics
import sys
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

LOG = logging.getLogger("outcome_verifier")

VERIFIER_VERSION = "1.0.0"

DEFAULT_RUBRIC_PATH = Path("config/verification_rubrics.yaml")
DEFAULT_OUTCOMES_PATH = Path("metrics/outcomes.parquet")
DEFAULT_BASELINE_WINDOW = "7d"
DEFAULT_AUDIT_WINDOW = "7d"

# --------------------------------------------------------------------------- #
# 1. Verdicts, signals and records
# --------------------------------------------------------------------------- #


class Outcome(str, Enum):
    """The four mutually exclusive end-of-run verdict