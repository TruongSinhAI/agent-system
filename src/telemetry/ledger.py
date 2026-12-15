```python
#!/usr/bin/env python3
"""Run ledger: append-only JSONL telemetry for agent tasks, plus reporting CLI.

Storage
-------
All runs are appended to `.ledger/runs.jsonl` (one JSON object per line).
Each record has the shape:

    {
      "id": "<uuid4 hex>",
      "ts": "2024-05-01T12:00:00.000000+00:00",
      "task_type": "code_review",
      "status": "ok",
      "duration_ms": 1834,
      "tokens_in": 4210,
      "tokens_out": 612,
      "cost_usd": 0.0134,
      "retry_count": 0,
      "model": "gpt-4o",
      "cache_hit": false
    }

Structured task ledger
----------------------
Richer-than-pass/fail telemetry lives in `data/ledger/tasks.jsonl` (one JSON
object per line). Each task record has the shape:

    {
      "task_id": "<uuid4 hex>",
      "timestamp": "2024-05-01T12:00:00.000000+00:00",
      "task_type": "code_review",
      "prompt_hash": "9f2c1b...",
      "model": "gpt-4o",
      "latency_ms": 1834,
      "input_tokens": 4210,
      "output_tokens": 612,
      "cost_usd": 0.0134,
      "tool_calls": ["read_file", "grep"],
      "retry_count": 0,
      "self_reported_confidence": 0.82,
      "verifier_score": 0.91
    }

`Ledger.query(filters)` selects records and `Ledger.aggregate(by=...)` groups
them by `task_type`, `hour`, or `tool`. `Ledger.backfill()` migrates legacy
`.ledger/runs.jsonl` rows into the new schema where the fields allow it.

Usage
-----
    ledger record --task-type code_review --status ok --duration-ms 1834 ...
    ledger report [--window 7d] [--group-by task_type]
    ledger top --by cost|duration [--window 7d] [--limit 10]
    ledger task --task-type code_review --model gpt-4o --latency-ms 1834 ...
    ledger query [--task-type X] [--model Y] [--since 7d] [--tool grep]
    ledger aggregate --by task_type|hour|tool [--since 7d]
    ledger backfill [--source .ledger/runs.jsonl]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

LEDGER_DIR = Path(os.environ.get("LEDGER_DIR", ".ledger"))
LEDGER_PATH = LEDGER_DIR / "runs.jsonl"

DATA_DIR = Path(os.environ.get("LEDGER_DATA_DIR", "data"))
TASK_LEDGER_DIR = DATA_DIR / "ledger"
TASK_LEDGER_PATH = TASK_LEDGER_DIR / "tasks.jsonl"

FIELDS = (
    "id",
    "ts",
    "task_type",
    "status",
    "duration_ms",
    "tokens_in",
    "tokens_out",
    "cost_usd",
    "retry_count",
    "model",
    "cache_hit",
)

TASK_FIELDS = (
    "task_id",
    "timestamp",
    "task_type",
    "prompt_hash",
    "model",
    "latency_ms",
    "input_tokens",
    "output_tokens",
    "cost_usd",
    "tool_calls",
    "retry_count",
    "self_reported_confidence",
    "verifier_score",
)

TOP_LIMIT = 10


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def append_record(record: Dict[str, Any]) -> Dict[str, Any]:
    """Append one normalized record to the ledger and return it."""
    normalized = {
        "id": record.get("id") or uuid.uuid4().hex,
        "ts": record.get("ts") or _now_iso(),
        "task_type": record.get("task_type") or "unknown",
        "status": record.get("status") or "ok",
        "duration_ms": int(record.get("duration_ms") or 0),
        "tokens_in": int(record.get("tokens_in") or 0),
        "tokens_out": int(record.get("tokens_out") or 0),
        "cost_usd": float(record.get("cost_usd") or 0.0),
        "retry_count": int(record.get("retry_count") or 0),
        "model": record.get("model") or "unknown",
        "cache_hit": bool(record.get("cache_hit", False)),
    }
    LEDGER_DIR.mkdir(parents=True