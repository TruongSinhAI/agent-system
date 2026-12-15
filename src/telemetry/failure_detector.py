```python
"""
near_miss.py -- Near-miss tracking instrumentation.

Two classes of events are tracked:

  * ``partial_success``
        The task "completed", but something degraded it:
          - it was retried before producing output
          - it produced degraded output (partial/low-quality/truncated)
          - it timed out but stayed under the hard timeout limit
          - a human had to correct it manually

  * ``silent_failure``
        The task returned success, but a downstream assertion failed
        within N subsequent steps (i.e. the failure surfaced later).

Events are appended to ``logs/telemetry.jsonl`` as newline-delimited JSON.
Each event carries a ``near_miss_reason`` field.

A daily rollup job (``run_daily_rollup``) aggregates the JSONL log and
writes ``logs/failure_rollup.csv``.

A self-audit job (``run_self_audit``) checks that the "zero failures"
claim is not an artifact of the measurement itself, and writes
``data/health/YYYY-MM-DD.json``.

Usage
-----
    from near_miss import (
        track_task,
        note_manual_correction,
        run_daily_rollup,
        run_self_audit,
    )

    @track_task(name="summarize", timeout_s=30.0, downstream_window=5)
    def summarize(ctx):
        ...

    run_daily_rollup()          # cron: 0 0 * * *
    run_self_audit()            # cron: 30 0 * * *
"""

from __future__ import annotations

import csv
import datetime as _dt
import functools
import json
import os
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

LOG_DIR = Path(os.environ.get("NEAR_MISS_LOG_DIR", "logs"))
TELEMETRY_PATH = LOG_DIR / "telemetry.jsonl"
ROLLUP_PATH = LOG_DIR / "failure_rollup.csv"

#: Where the daily self-audit health reports are written.
HEALTH_DIR = Path