"""Success-pattern distiller.

Runs after every batch of completed tasks. For each task that finished with
``status == "success"`` it extracts an observation tuple:

    (task_type, input signature, tool/agent sequence used, duration, retry count)

and upserts a compact *playbook* entry into the knowledge base, keyed by
``task_type``.

Entries are persisted as JSONL at ``knowledge/playbooks.jsonl`` with the shape:

    {
      "task_type": "...",
      "canonical_steps": ["agent::tool", ...],
      "avg_latency_ms": 1234,
      "sample_task_ids": ["t1", "t2", ...],
      "confidence": 0.0,
      "last_verified": "2024-01-01T00:00:00Z"
    }

The module exposes ``PlaybookDistiller`` plus a ``post_task_hook`` factory so the
distiller fires automatically from the existing post-task hook instead of being
invoked manually.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

__all__ = [
    "PlaybookDistiller",
    "PostTaskPlaybookHook",
    "post_task_hook",
    "install",
    "install_into",
    "PLAYBOOK_PATH",
]

PLAYBOOK_PATH = Path(os.environ.get("PLAYBOOK_PATH", "knowledge/playbooks.jsonl"))

MAX_SAMPLE_TASK_IDS = 20
LATENCY_EWMA_ALPHA = 0.3
SAMPLES_FOR_FULL_CONFIDENCE = 12
RECENCY_HALF_LIFE_DAYS = 30.0
FAILURE_PENALTY_PER_FAIL = 0.05
MAX_FAILURE_PENALTY = 0.4

SUCCESS_STATUSES = frozenset({"success", "succeeded", "ok", "completed"})
TERMINAL_STATUSES = frozenset(
    {"success", "succeeded", "ok", "completed", "failed