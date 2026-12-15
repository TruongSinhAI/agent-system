"""knowledge/hook.py — post-task knowledge capture hook.

Writes one structured entry per completed task (success *or* failure) to
``knowledge/entries/<task_id>.json`` using the schema::

    {task_id, timestamp, task_type, inputs_hash, tool_calls[], duration_ms,
     token_cost, retry_count, verification_result, summary, tags[]}

Every write goes through a dedup step: the identity of an entry is
``SHA-256(inputs_hash + task_type)``. A repeat of an already-captured task
therefore *merges* into the existing file — bumping ``occurrence_count`` and
refreshing the aggregate latency/token counters — instead of creating a
duplicate file.

On top of capture, the module owns two maintenance jobs:

* **Nightly compaction** — every ``COMPACTION_INTERVAL_SECONDS`` (and once on
  shutdown) every entry whose ``occurrence_count >= COMPACTION_THRESHOLD`` is
  promoted into ``knowledge/patterns.md``, a human-readable digest of the
  recurring task shapes.
* **Seeding** — ``seed_from_logs()`` replays the last ``SEED_WINDOW_DAYS``
  days of task logs so the knowledge base goes from an empty directory to a
  populated corpus on first run.

Entry point: ``autocapture.record(...)``, called from the task-completion
hook in ``src/core/executor.py``.
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

KNOWLEDGE_ROOT = Path(os.environ.get("KNOWLEDGE_ROOT", "knowledge"))
ENTRIES_DIR = KNOWLEDGE_ROOT / "entries"
INDEX_PATH = ENTRIES_DIR / ".index.json"
PATTERNS_PATH = KNOWLEDGE_ROOT / "patterns.md"
TASK_LOG_PATH = Path(os.environ.get("TASK_LOG", "logs/tasks.jsonl"))

SCHEMA_VERSION = 1

SEED_WINDOW_DAYS = 7
COMPACTION_THRESHOLD = 5
COMPACTION_INTERVAL_SECONDS = 24 * 60 * 60

# Fields of an entry file, in canonical order.
ENTRY_FIELDS: tuple[str, ...] = (
    "task_id",
    "timestamp",
    "task_type",
    "inputs_hash",
    "tool_calls",
    "duration_ms",
    "token_cost",
    "retry_count",
    "verification_result",
    "summary",
    "tags",
)

# Aggregate bookkeeping that lives alongside the canonical fields.
META_FIELDS: tuple[str, ...] = (
    "occurrence_count",
    "total_duration_ms",
    "total_token_cost",
    "first_seen",
    "last_seen",
)

# --------------------------------------------------------------------------
# Normalization helpers
# --------------------------------------------------------------------------

_WS_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[^\w\s%.-]", re.UNICODE)


def normalize_intent(text: str) -> str:
    """Reduce a raw prompt/intent to an embeddings-ready canonical string.

    Lowercases, strips punctuation, collapses whitespace and trims, so that
    semantically identical prompts normalize to byte-identical strings.
    """
    if not text:
        return ""
    lowered = text.strip().lower()
    lowered = _PUNCT_RE.sub(" ", lowered)
    lowered = _WS_RE.sub(" ", lowered)
    return lowered.strip()


def inputs_hash(text: str) -> str:
    """Stable 16-hex-char digest of a task's input payload."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def dedupe_key(inputs_hash_value: str, task_type: str) -> str:
    """Deduplication identity: SHA-256 of inputs_hash + task_type."""
    return hashlib.sha256(
        f"{inputs_hash_value}\x1f{task_type}".encode("utf-8")
    ).hexdigest()[:32]


def normalize_tool_calls(calls: Sequence[Any]) -> list[str]:
    """Canonical form of a tool call sequence.

    Strips, lowercases and drops empty entries so that ``["Shell", "shell "]``
    and ``["Shell"]`` collapse identically.
    """
    out: list[str] = []
    for call in calls or ():
        name = str(call or "").strip().lower()
        if name:
            out.append(name)
    return out


def normalize_tags(tags: Iterable[str] | None) -> list[str]:
    """Deduplicated, lowercased, order-preserved tag list."""
    seen: set[str] = set()
    out: list[str] = []
    for tag in tags or ():
        cleaned = str