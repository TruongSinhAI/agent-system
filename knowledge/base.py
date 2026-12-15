```python
"""Auto-extraction pipeline for the knowledge base.

Runs as a post-hook at the end of every successful task and upserts a
compact "prior solution" record into a SQLite-backed knowledge store:

    knowledge/auto_entries.db

Schema (exactly as specified):

    auto_entries(
        id                    INTEGER PRIMARY KEY AUTOINCREMENT,
        task_signature_hash   TEXT    NOT NULL UNIQUE,
        task_type             TEXT    NOT NULL,
        tool_sequence_json    TEXT    NOT NULL,
        params_json           TEXT    NOT NULL,
        duration_ms           INTEGER NOT NULL,
        created_at            TEXT    NOT NULL,
        success_count         INTEGER NOT NULL,
        usage_count           INTEGER NOT NULL
    )

Public API
----------
    store = KnowledgeStore()                  # or AutoExtractionPipeline()
    store.lookup(task_signature)  -> ranked prior solutions
    store.record(result)          -> upsert one observation
    store.stats(task_type)        -> {"p50": ..., "p95": ...}

    install(store)                # wires the post-hook into a task runner

Wiring is duck-typed: `install()` will use `runner.register_post_hook`,
`runner.add_post_hook`, `runner.post_hooks.append`, or fall back to wrapping
`runner.run` / `runner.execute` -- so the currently-empty knowledge base fills
itself with zero manual effort and zero changes to existing call sites.

The hook is failure-isolated: an extraction error is logged and swallowed so it
can never break (or slow-fail) a task that already succeeded.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "DEFAULT_DB_PATH",
    "KnowledgeStore",
    "AutoExtractionPipeline",
    "AutoExtractionPostHook",
    "TaskResult",
    "TaskCapture",
    "task_signature_hash",
    "output_hash",
    "install",
    "percentile",
]

log = logging.getLogger("knowledge.auto_extract