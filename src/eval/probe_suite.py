```python
"""Synthetic probe runner for the agent build.

Usage
-----
    python -m src.eval.probe_suite --suite core --schedule daily

The runner executes a deterministic set of synthetic probes ("task probes")
against the *current build*, inside an isolated sandbox, records
outcome level + latency + token cost per probe, diffs the run against the
previous recorded run, alerts on regressions / latency drift, appends the run
to ``metrics/probe_history.jsonl`` and emits a ``probe_status`` dashboard
widget payload.

Design notes
------------
* Probes are deterministic: fixed fixtures, fixed seeds, frozen virtual
  clock, ``PYTHONHASHSEED=0``, no network, no wall-clock-dependent logic.
* Every probe declares an *expected* outcome level; the runner asserts the
  observed level matches.  Edge cases (empty input, malformed input, tool
  timeout, permission denied, rate-limit response) are first-class probes.
* Regression semantics: any probe that is not ``SUCCESS_CLEAN`` is an alert.
  Latency alert: p95 of the current run rises more than 25% versus the 7-day
  rolling baseline.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

MODULE_NAME = "src.eval.probe_suite"
WIDGET_ID = "probe_status"
HISTORY_FILENAME = "probe_history.jsonl"
WIDGET_FILENAME = "probe_status.json"

SCHEMAS = ("daily", "hourly", "weekly", "on-demand", "ci")

P95_LATENCY_REGRESSION_RATIO = 0.25
BASELINE_WINDOW_DAYS = 7
SANDBOX_TIMEOUT_SECONDS = 20.0
TOKEN_BUDGET_DEFAULT = 4096

# --------------------------------------------------------------------------
# Outcome model
# --------------------------------------------------------------------------


class OutcomeLevel(str, Enum):
    """Ordered