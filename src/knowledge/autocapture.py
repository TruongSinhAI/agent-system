knowledge/hook.py — post-task knowledge capture hook.

Appends a structured record to ``knowledge/base.jsonl`` for every completed
task (success *or* failure), deduplicating on ``prompt_hash + task_type`` so
that repeated identical tasks collapse into a single entry whose
``occurrence_count`` is incremented.

Wired into the task lifecycle as a ``finally``-block, so the record is written
even when the task raises.

On top of that raw capture, this module runs an automatic **knowledge
distillation** pass: after every ``N=25`` completed tasks (and once more on
shutdown) the buffered successful trajectories are clustered by
``(task_type, tool_sequence, args_signature)``, clusters with at least
``min_occurrences`` members are condensed into a compact pattern entry, and
that entry is appended to the same knowledge base. Pattern entries are keyed by
a hash of the normalized tool sequence, so re-running distillation over
overlapping windows converges on a stable set of patterns instead of
bloating the file.

Entry point: ``autocapture.run(limit=25, min_occurrences=2)``, called from the
task-completion hook in ``src/core/executor.py``.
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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

DEFAULT_KNOWLEDGE_PATH = Path(os.environ.get("KNOWLEDGE_BASE", "knowledge/base.jsonl"))
SCHEMA_VERSION = 1

DEFAULT_DISTILL_LIMIT = 25
DEFAULT_MIN_OCCURRENCES = 2

# Fields that always exist on a record, in canonical order.
RECORD_FIELDS: tuple[str, ...] = (
    "task_id",
    "timestamp",
    "task_type",
    "normalized_intent",
    "tools_invoked",
    "prompt_hash",
    "duration_ms",
    "token_cost",
    "retries",
    "verification_result",
    "occurrence_count",
)

# Fields of a distilled pattern entry, in canonical order.
PATTERN_FIELDS: tuple[str, ...] = (
    "id",
    "pattern",
    "task_type",
    "winning_tool_sequence",
    "avg_latency_ms",
    "avg_tokens",
    "success_count",
    "last_seen",
    "example_payload",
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


def prompt_hash(text: str) -> str:
    """Stable 16-hex-char digest of a prompt."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def dedupe_key(prompt_hash_value: str, task_type: str) -> str:
    """Deduplication identity: prompt_hash + task_type."""
    return hashlib.sha256(
        f"{prompt_hash_value}\x1f{task_type}".encode("utf-8")
    ).hexdigest()[:32]


def normalize_tool_sequence(tools: Sequence[str]) -> tuple[str, ...]:
    """Canonical form of a tool call sequence.

    Strips, lowercases and drops empty entries so that ``["Shell", "shell "]``
    and ``["Shell"]`` hash identically.
    """
    out: list[str] = []
    for tool in tools or ():
        name = str(tool or "").strip().lower()
        if name:
            out.append(name)
    return tuple(out)


def tool_sequence_hash(tools: Sequence[str]) -> str:
    """Stable digest of a normalized tool sequence — the pattern identity."""
    joined = "\x1f".join(normalize_tool_sequence(tools))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def args_signature(payload: Any) -> str:
    """Order-insensitive digest of a call's argument payload."""
    try:
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        canonical = repr(payload)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def pattern_key(task_type: str, tool_hash: str, args_hash: str) -> str:
    """Clustering identity: (task_type, tool_sequence, args_signature)."""
    return hashlib.sha256(
        f"{task_type}\x1f{tool_hash}\x1f{args_hash}".encode("utf-8")
    ).hexdigest()[:24]


# --------------------------------------------------------------------------
# Record
# --------------------------------------------------------------------------


@dataclass
class TaskRecord:
    task_id: str
    timestamp: str
    task_type: str
    normalized_intent: str
    tools_invoked: list[str]
    prompt_hash: str
    duration_ms: int
    token_cost: int
    retries: int
    verification_result: str
    occurrence_count: int = 1
    # Internal, never serialized.
    _dedupe_key: str = field(default="", repr=False, compare=False)

    def to_json(self) -> str:
        payload = {k: asdict(self)[k] for k in RECORD_FIELDS}
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, line: str) -> "TaskRecord":
        data = json.loads(line)
