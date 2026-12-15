```python
"""post_task_ingestor.py

Post-completion knowledge-base ingestor.

Runs after *every* task completes (success or failure) and writes a structured
KB entry describing what the agent actually did:

    {
        "task_type":           str,
        "normalized_intent":   str,
        "tool_sequence":       List[str],
        "params_hash":         str,
        "duration_ms":         int,
        "verification_score":  Optional[float],
        "reusable_pattern":    str,
        ...auxiliary metadata...
    }

Design notes
------------
* ``should_ingest(task)`` is a cheap heuristic gate.  Trivial one-off tasks
  (a single tool call, sub-2s wall clock, no retries) are dropped on the floor;
  multi-step tasks, retried tasks and low-confidence verifications are kept.
* Entries live in an append-only JSONL store at ``data/kb/entries.jsonl``
  (optionally mirrored into a SQLite index for fast lookups).
* Dedupe is a stable hash key over ``(task_type, tool_sequence)``.  A repeat of
  an already-known shape does not create a second row: it bumps ``access_count``
  / ``hit_count`` and refreshes ``last_seen_at``.
* The store is capped at ``MAX_ENTRIES`` (5000).  Overflow evicts LRU entries
  ranked by access count first, then by recency.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "Task",
    "ToolCall",
    "PostTaskIngestor",
    "normalize_intent",
    "DEFAULT_KB_PATH",
    "MAX_ENTRIES",
]

DEFAULT_KB_PATH = "data/kb/entries.jsonl"
DEFAULT_SQLITE_PATH = "data/kb/index.sqlite3"
MAX_ENTRIES = 5000

# ---------------------------------------------------------------------------
# Heuristic gate thresholds
# ---------------------------------------------------------------------------
TRIVIAL_DURATION_MS