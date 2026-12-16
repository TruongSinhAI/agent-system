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

Playbook capture (post-task hook)
---------------------------------

``post_task_hook()`` is the second, narrower capture path: it runs after
*every* task — success, failure and timeout alike, because the executor
invokes it from its ``finally`` block — and writes a structured entry to
``kb/entries/<task_id>.json``::

    {task_type, intent_normalized, tool_sequence, args_schema, duration_ms,
     tokens_used, retries, prompt_hash, timestamp}

Deduplication for this path keys on ``SHA-256(intent_normalized +
tool_sequence)`` rather than on the raw prompt, so the ~213 tasks the
executor runs per day collapse into a small set of canonical playbooks
instead of a pile of raw logs. The first task of a shape owns the
``kb/entries/<task_id>.json`` file; later repeats merge into it and only
touch the aggregate counters.

Wire it up with ``wire_post_task_hook(executor)``.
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

# Playbook capture lives under its own root so raw task logs and canonical
# playbooks never share a directory.
KB_ROOT = Path(os.environ.get("KB_ROOT", "kb"))
KB_ENTRIES_DIR = KB_ROOT / "entries"
KB_INDEX_PATH = KB_ENTRIES_DIR / ".index.json"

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

# Fields of a playbook file, in canonical order.
PLAYBOOK_FIELDS: tuple[str, ...] = (
    "task_type",
    "intent_normalized",
    "tool_sequence",
    "args_schema",
    "duration_ms",
    "tokens_used",
    "retries",
    "prompt_hash",
    "timestamp",
)

# Aggregate bookkeeping that lives alongside the canonical fields.
META_FIELDS: tuple[str, ...] = (
    "occurrence_count",
    "total_duration_ms",
    "total_token_cost",
    "first_seen",
    "last_seen",
)

# Aggregate bookkeeping for playbooks.
PLAYBOOK_META_FIELDS: tuple[str, ...] = (
    "occurrence_count",
    "total_duration_ms",
    "total_tokens_used",
    "total_retries",
    "outcomes",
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
        cleaned = str(tag or "").strip().lower()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def normalize_tool_sequence(calls: Sequence[Any]) -> list[str]:
    """Canonical, order-preserving tool sequence for playbook dedup.

    Unlike :func:`normalize_tool_calls` this keeps repeats — ``["Read",
    "Read"]`` is a *different* playbook shape from ``["Read"]`` — but still
    strips and lowercases each name.
    """
    out: list[str] = []
    for call in calls or ():
        name = str(call or "").strip().lower()
        if name:
            out.append(name)
    return out


def tool_sequence_digest(tool_sequence: