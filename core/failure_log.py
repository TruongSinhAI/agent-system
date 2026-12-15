```python
"""Task execution instrumentation: failure taxonomy, retry policy, and reporting.

Every task run is wrapped so that exceptions are classified into a stable
taxonomy, persisted append-only to ``failures/YYYY-MM.jsonl`` (one shard per
calendar month), and aggregated into a category histogram that is appended to
the summary report.

Reads are windowed by an explicit ``--window`` argument (default ``30d``)
instead of a hard 7-day cap, and may be narrowed further with ``--since``.
At startup the store is checked for staleness: if nothing has been written in
more than 14 days a warning is logged so that "no failures" can be
distinguished from "logging is broken".
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import time
import traceback
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional


# --------------------------------------------------------------------------
# Failure taxonomy
# --------------------------------------------------------------------------

class FailureCategory(str, Enum):
    TIMEOUT = "timeout"
    TOOL_ERROR = "tool_error"
    AUTH = "auth"
    SCHEMA_MISMATCH = "schema_mismatch"
    RATE_LIMIT = "rate_limit"
    UNKNOWN = "unknown"


TRANSIENT_CATEGORIES = frozenset(
    {FailureCategory.TIMEOUT, FailureCategory.RATE_LIMIT}
)

MAX_ATTEMPTS = 3  # 1 initial attempt + up to 3 retries
BASE_BACKOFF_SECONDS = 1.0
BACKOFF_JITTER = 0.25

# Append-only, month-sharded store.
FAILURE_DIR = Path(os.environ.get("FAILURES_DIR", "failures"))

# Read window: explicit, defaulting to 30 days (no hard 7d cap).
DEFAULT_WINDOW = "30d"
# Warn when the store has been silent for longer than this.
STALENESS_WARN_DAYS = 14

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------

_TIMEOUT_MARKERS = ("timeout", "timed out", "deadline exceeded", "etimedout")
_AUTH_MARKERS = (
    "unauthorized",
    "forbidden",
    "401",
    "403",
    "invalid token",
    "credential",
