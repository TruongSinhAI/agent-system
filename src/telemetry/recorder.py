"""Task executor with structured JSONL instrumentation.

Emits one record per task to logs/tasks.jsonl:

    {task_id, created_at, task_type, latency_ms, token_in, token_out,
     tool_call_count, retry_count, tool_calls[], cache_hit, error_class,
     verified}

`verified` remains the boolean success flag; every other metric above is
persisted alongside it so aggregates never need to be recomputed from raw
traces. Append is atomic (single write(2) to an O_APPEND fd, line-terminated)
and files are rotated daily with a 30-day retention window.

A secondary index (logs/index.json) maps task_type -> [(created_at, task_id)]
and created_at -> [task_id]. It is write-only for new records: no backfill is
performed over pre-existing lines.

`--trace` additionally captures the full prompt/response for any task where
retry_count > 0 or latency_ms > the rolling p95, writing to logs/traces.jsonl.

`stats --by task_type` aggregates the log by the task_type label.
"""

from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import (
    Any,
    Callable,
    Deque,
    Dict,
    Iterable,
    Iterator,
    List,
    Optional,
    Tuple,
)

LOG_DIR = Path(os.environ.get("TASK_LOG_DIR", "logs"))
TASKS_FILE = LOG_DIR / "tasks.jsonl"
TRACES_FILE = LOG_DIR / "traces.jsonl"
INDEX_FILE = LOG_DIR / "index.json"
RETENTION_DAYS = 30
P95_WINDOW = 1000  # rolling sample size for the p95 threshold


# --------------------------------------------------------------------------
# Record
# --------------------------------------------------------------------------

@dataclass
class TaskRecord:
    task_id: str
    created_at: str
    task_type: str
    latency_ms: float
    token_in: int
    token_out: int
    tool_call_count: int
    retry_count: int
    tool_calls: List[str] = field(default_factory=list)
    cache_hit: bool = False