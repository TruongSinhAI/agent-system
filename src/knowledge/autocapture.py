"""
knowledge/hook.py — post-task knowledge capture hook.

Appends a structured record to ``knowledge/base.jsonl`` for every completed
task (success *or* failure), deduplicating on ``prompt_hash + task_type`` so
that repeated identical tasks collapse into a single entry whose
``occurrence_count`` is incremented.

Wired into the task lifecycle as a ``finally``-block, so the record is written
even when the task raises.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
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
        known = {f: data.get(f) for f in RECORD_FIELDS}
        return cls(
            task_id=known["task_id"] or "",
            timestamp=known["timestamp"] or "",
            task_type=known["task_type"] or "",
            normalized_intent=known["normalized_intent"] or "",
            tools_invoked=list(known["tools_invoked"] or []),
            prompt_hash=known["prompt_hash"] or "",
            duration_ms=int(known["duration_ms"] or 0),
            token_cost=int(known["token_cost"] or 0),
            retries=int(known["retries"] or 0),
            verification_result=known["verification_result"] or "",
            occurrence_count=int(known["occurrence_count"] or 1),
            _dedupe_key=data.get("_dedupe_key")
            or dedupe_key(known["prompt_hash"] or "", known["task_type"] or ""),
        )


# --------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------


class KnowledgeBase:
    """Append-only JSONL store with in-memory dedupe index."""

    def __init__(self, path: Path | str = DEFAULT_KNOWLEDGE_PATH) -> None:
        self.path = Path(path)
        self._index: dict[str, int] = {}  # dedupe_key -> line offset (1-based)
        self._loaded = False

    # -- loading -----------------------------------------------------------

    def _load(self) -> None:
        if self._loaded:
            return
        self._index.clear()
        if not self.path.exists():
            self._loaded = True
            return
        with self.path.open("r", encoding="utf-8") as fh:
            for offset, line in enumerate(fh, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = TaskRecord.from_json(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                self._index[rec._dedupe_key] = offset

        self._loaded = True

    # -- writes -------------------------------------------------------------

    def record(self, record: TaskRecord) -> TaskRecord:
        """Insert or collapse ``record`` into the store.

        Returns the record as persisted (occurrence_count updated in place).
        """
        self._load()
        key = record._dedupe_key or dedupe_key(record.prompt_hash, record.task_type)
        record._dedupe_key = key

        if key in self._index:
            offset = self._index[key]
            existing = self._read_line(offset)
            if existing is not None:
                record.occurrence_count = existing.occurrence_count + 1
                record.task_id = existing.task_id or record.task_id
                record.timestamp = record.timestamp  # keep newest observation
                self._rewrite_line(offset, record)
                return record

        record.occurrence_count = 1
        self._append(record)
        self._index[key] = self._line_count()
        return record

    def _append(self, record: TaskRecord) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(record.to_json() + "\n")

    def _line_count(self) -> int:
        if not self.path.exists():
            return 0
        with self.path.open("r", encoding="utf-8") as fh:
            return sum(1 for _ in fh)

    def _read_line(self, offset: int) -> TaskRecord | None:
        if not self.path.exists():
            return None
        with self.path.open("r", encoding="utf-8") as fh:
            for i, line in enumerate(fh, start=1):
                if i == offset:
                    line = line.strip()
                    if not line:
                        return None
                    try:
                        return TaskRecord.from_json(line)
                    except (json.JSONDecodeError, ValueError):
                        return None
        return None

    def _rewrite_line(self, offset: int, record: TaskRecord) -> None:
        """Replace line ``offset`` in place (atomic temp-file rewrite)."""
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with self.path.open("r", encoding="utf-8") as src, tmp.open(
            "w", encoding="utf-8"
        ) as dst:
            for i, line in enumerate(src, start=1):
                if i == offset:
                    dst.write(record.to_json() + "\n")
                else:
                    dst.write(line)
        os.replace(tmp, self.path)

    # -- reads --------------------------------------------------------------

    def entries(self) ->