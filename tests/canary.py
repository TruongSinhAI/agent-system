```python
"""Synthetic canary suite for the task system.

Runs a fixed set of deterministic smoke tasks on a schedule so that the
pipeline is exercised even on days with zero real failures.  Every task has
a pinned expected output hash; any drift, crash, hang or non-green status is
an alert.

Usage
-----
    python -m tests.canary --json        # run suite, emit JSON, append JSONL
    python -m tests.canary               # human readable summary
    python -m tests.canary --coverage    # task types with no canary
    python -m tests.canary --bless       # rewrite pinned hashes from output

Cron (every 15 minutes, appends to metrics/canary.jsonl):

    */15 * * * * cd /srv/app && \
        CANARY_METRICS=metrics/canary.jsonl \
        CANARY_WEBHOOK=https://hooks.internal/alerts \
        /usr/bin/python3 -m tests.canary --json \
        >> logs/canary.out 2>> logs/canary.err

Exit codes: 0 = all green, 1 = at least one non-green result, 2 = harness
error (suite could not run at all, which is itself alerted by the cron
wrapper's `|| ` branch if you add one).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import traceback
import urllib.request
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

CANARY_VERSION = 1
DEFAULT_METRICS_PATH = os.path.join("metrics", "canary.jsonl")
DEFAULT_TASK_TIMEOUT_S = 5.0
HANG_S = 30.0  # longer than any per-task timeout, forces the timeout path
HASH_LEN = 16

# Task types the system is expected to handle.  Kept in sync with the real
# registry when it is importable; see registered_task_types().
FALLBACK_TASK_TYPES: Tuple[str, ...] = ("extract", "transform", "notify")


# --------------------------------------------------------------------------
# registry
# --------------------------------------------------------------------------
def registered_task_types() -> Tuple[str, ...