"""Auto-capture pipeline for the agent knowledge base.

Every completed task is written back into a local SQLite store (``knowledge.db``)
so that recurring task types improve instead of being rediscovered.

Capture record (per completed task)::

    {
        "task_signature": {"intent": <normalized intent>, "tool_calls": [...]},
        "approach_steps": [<step>, ...],
        "params": {...},
        "duration_ms": float,
        "outcome": "success" | "failure",
        "verification_evidence": <text or structured evidence>,
    }

The primary key is ``signature_hash`` = SHA-256 of the canonical JSON
representation of the normalized task signature (normalized intent + tool calls).
Because that hash is UNIQUE, repeated task types UPDATE the existing row
(``hit_count`` incremented, last ``N`` successful traces retained) instead of
inserting a duplicate.

Main table columns: id, signature_hash, intent_text, steps_json, hit_count,
success_count, fail_count, last_used_at, avg_duration_ms, quality_score.

Successful traces (steps + params + evidence + duration) are kept in the
auxiliary ``task_traces`` table, trimmed to the most recent ``max_traces``
successful entries per signature.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "DEFAULT_DB_PATH",
    "DEFAULT_MAX_TRACES",
    "KnowledgeBase",
    "KnowledgeEntry",
    "TaskCapture",
    "ToolCall",
    "capture_task",
    "record_task",
    "normalize_intent",
    "compute_signature_hash",
]

DEFAULT_DB_PATH = "knowledge.db"
DEFAULT_MAX_TRACES = 5
SUCCESS = "success"
FAILURE = "failure"

# Keys that never take part in signature normalization (volatile / noisy).
_VOLATILE_PARAM_KEYS = frozenset(
    {
        "timestamp",
       