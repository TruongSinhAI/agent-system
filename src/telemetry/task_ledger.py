```python
"""Persistent task ledger for agent telemetry.

Every completed agent task is appended as a single JSONL record to
``data/ledger/tasks.jsonl``.  Records are write-once, append-only and
crash-safe (line-buffered ``fsync`` under an inter-process lock), so the
ledger can be treated as an immutable event log.

Record schema (one JSON object per line)::

    {
      "task_id":       "7f3c1e5a-...",        # uuid4 hex
      "timestamp":     "2024-05-17T09:31:02.418312+00:00",
      "agent_type":    "planner",
      "prompt_hash":   "sha256:9a1c...",      # salted, truncated digest
      "tool_calls":    [{"name": "shell", "ok": true, "latency_ms": 42}, ...],
      "tokens_in":     1834,
      "tokens_out":    512,
      "latency_ms":    9123,
      "retries":       1,
      "success":       true,
      "error_class":   null,
      "confidence":    0.82                   # self-reported, 0.0 - 1.0
    }

Companion aggregator: ``src/telemetry/ledger_report.py`` reads this file and
emits daily rollups to ``data/ledger/daily/<date>.json`` (success rate,
p50/p95 latency, retry rate, top-5 error classes).
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, MutableMapping, Sequence

__all__ = [
    "TaskLedger",
    "TaskRecord",
    "TaskSpan",
    "LEDGER_PATH",
    "LEDGER_DIR",
    "DAILY_DIR",
    "LedgerError",
]

SCHEMA_VERSION = 1
LEDGER_DIR = Path(os.environ.get