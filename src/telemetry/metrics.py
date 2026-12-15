Task telemetry: per-task metrics, emitted as JSON lines and summarised daily.

Replaces the old binary success/failure counter with structured collection.
Every completed task appends exactly one JSON line to
``data/metrics/tasks.jsonl``::

    {
      "task_id": "task-0187",
      "timestamp": "2024-05-17T09:12:44.512310Z",
      "status": "failure",
      "duration_ms": 1284,
      "token_in": 3120,
      "token_out": 842,
      "tool_call_count": 6,
      "retry_count": 1,
      "verifier_score": 0.87,
      "error_class": "verifier_rejected"
    }

``status`` is ``"success"`` or ``"failure"``.  ``error_class`` is ``null`` on
success and a stable, low-cardinality class on failure (see
``KNOWN_ERROR_CLASSES``).

Aggregation lives in ``src/telemetry/report.py``, which renders a daily
summary (p50/p95 latency, mean tokens/task, retry rate, mean verifier
score) plus a week-over-week delta.

"""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_METRICS_PATH = Path("data/metrics/tasks.jsonl")
METRICS_PATH_ENV = "TASK_METRICS_PATH"

STATUS_SUCCESS = "success"
STATUS_FAILURE = "failure"
VALID_STATUSES = frozenset({STATUS_SUCCESS, STATUS_FAILURE})

ERROR_TIMEOUT = "timeout"
ERROR_VERIFIER_REJECTED = "verifier_rejected"
ERROR_TOOL = "tool_error"
ERROR_MODEL = "model_error"
ERROR_INTERNAL = "internal"

KNOWN_ERROR_CLASSES = frozenset(
    {
        ERROR_TIMEOUT,
        ERROR_VERIFIER_REJECTED,
        ERROR_TOOL,
        ERROR_MODEL,
        ERROR_INTERNAL,
    }
