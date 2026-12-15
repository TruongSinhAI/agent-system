```python
"""agentctl.metrics — task metrics persistence and the `agentctl metrics` CLI.

Every task execution appends a single JSON record to ``metrics/events.jsonl``
(under the agentctl state directory).  The ``agentctl metrics`` command reads
that file back and produces human-readable terminal reports:

    agentctl metrics summary [--window 7d] [--markdown]
    agentctl metrics by-type [--window 7d] [--min-samples N] [--markdown]
    agentctl metrics trend --window 7d [--bucket day] [--markdown]
    agentctl metrics export --json [--window 7d] [--events]

The persistence half of this module (``record_task``, ``TaskMetrics``,
``observe_task``) is intentionally dependency-free so the runner can import it
without pulling in the CLI argument parsing code.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "EVENTS_FILENAME",
    "METRICS_SCHEMA_VERSION",
    "TaskEvent",
    "TaskMetrics",
    "metrics_path",
    "record_task",
    "observe_task",
    "iter_events",
    "load_events",
    "summarize",
    "by_type",
    "trend",
    "export",
    "register",
    "main",
]

EVENTS_FILENAME = "events.jsonl"
METRICS_SCHEMA_VERSION = 1
SUCCESS_STATUSES = frozenset({"success", "ok", "succeeded", "completed"})
FAILURE_STATUSES = frozenset({"failure", "failed", "error", "timeout", "cancelled", "canceled"})


# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #
def state_dir() -> Path:
    """Return the agentctl state directory (``$AGENTCTL_HOME`` or ``./.agentctl``)."""
    env = os.environ.get("AGENTCTL_HOME")
    if env:
        return Path(env).expanduser()
    return Path.cwd() /