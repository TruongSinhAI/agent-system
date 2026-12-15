"""Post-task reflection hook.

Runs automatically after every completed task and writes a knowledge entry
that records *what was tried and what worked*, so later tasks can start from a
proven pattern instead of re-deriving one. No user action is required: the hook
is attached to the task executor's completion path and fires on every finish.

Entry shape -- ``knowledge/entries/<task_type_hash>.json``::

    {
      "id":             "refl_01HZ8Y...",
      "task_type":      "sql.generate",
      "pattern":        "<winning approach or prompt fragment>",
      "params":         { "<normalized inputs/params>": ... },
      "outcome":        "success" | "partial" | "failure",
      "confidence":     0.0,
      "created_at":     "2024-05-01T12:00:00Z",
      "source_task_id": "task_9f2c1e"
    }

Deduplication is by the hash of the normalized task type: a repeated task type
updates the existing entry (merging params, refreshing the winning pattern when
the new run is at least as confident) instead of piling up duplicates.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, Mapping, Optional

__all__ = [
    "ENTRY_FIELDS",
    "KnowledgeStore",
    "ReflectionHook",
    "install",
    "task_type_hash",
    "normalize_task_type",
    "normalize_success_signature",
]

ENTRY_FIELDS = (
    "id",
    "task_type",
    "pattern",
    "params",
    "outcome",
    "confidence",
    "created_at",
    "source_task_id",
)

DEFAULT_KNOWLEDGE_DIR = Path(os.environ.get("KNOWLEDGE_DIR", "knowledge"))
ENTRIES_SUBDIR = "entries"

MAX_PATTERN_CHARS = 4000
MAX_PARAMS_DEPTH = 6
MAX_CONTAINER_ITEMS = 64

_SECRET_KEY