"""Post-task knowledge extraction hook.

Runs after every *successful* task, parses the execution trace, distills a
reusable "learning" record with a cheap local LLM pass, deduplicates it
against the existing knowledge base by semantic similarity, and persists it to
``data/kb.sqlite`` behind an FTS5 index.

Candidate staging
-----------------
Every successful task also emits a *candidate* KB entry::

    {task_type, inputs_hash, prompt_version, tool_chain,
     duration_ms, tokens, output_schema, confidence}

Candidates land in the ``kb_candidates`` staging table, keyed by a signature
hash of ``task_type + tool_chain``.  A candidate is promoted into the main
knowledge base (``knowledge``) once the same signature has been observed
``>= 3`` times (``DEFAULT_CANDIDATE_PROMOTE_COUNT``); further occurrences only
bump the counter and refresh the aggregate statistics.

The hook is wired into the task executor's completion path --
``src/core/executor.py``, immediately after ``status = success`` is set -- via
``install_auto_extract(runner, cfg)`` or by calling ``post_task_hook`` directly.

Public surface
--------------
``extract_and_store(task_record)``   -- the hook itself (idempotent, never raises)
``post_task_hook(task_record)``      -- candidate-emitting completion hook
``KnowledgeExtractor``               -- injectable/ configurable implementation
``KnowledgeStore``                   -- sqlite/ FTS5 persistence + staging table
``install_auto_extract(runner, cfg)``-- wires the hook into a task runner
``search(query, k)``                 -- FTS5 retrieval helper

Config
------
    knowledge:
      auto_extract: true          # master switch
      db_path: data/kb.sqlite
      similarity_threshold: 0.88
      candidate_promote_count: 3  # occurrences needed to promote
      embedding:
        provider: local           # local | http
        base_url: http://127.0.0.1:11434/v1
        model: nomic-embed-text
        dim: 384
      llm:
        base_url: http://127.0.0.1:11434/v1
        model: llama3.2:3b
        max_tokens: 400
        temperature: 0.1
      max_tags: 8
      min_confidence: 0.0         # below this, drop the learning
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

log = logging.getLogger("knowledge")

__all__ = [
    "extract_and_store",
    "post_task_hook",
    "KnowledgeExtractor",
    "KnowledgeStore",
    "install_auto_extract",
    "search",
    "LearningRecord",
    "CandidateRecord",
    "TraceSummary",
]

DEFAULT_DB_PATH = "data/kb.sqlite"
DEFAULT_SIMILARITY_THRESHOLD = 0.88
DEFAULT_EMBED_DIM = 384
DEFAULT_CANDIDATE_PROMOTE_COUNT = 3
SCHEMA_VERSION = 2

_CANDIDATE_FIELDS = (
    "task_type",
    "inputs_hash",
    "prompt_version",
    "tool_chain",
    "duration_ms",
    "tokens",
    "output_schema",
    "confidence",
)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _stable_hash(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def candidate_signature(task_type: str, tool_chain: Sequence[str]) -> str:
    """Deduplication key: hash of ``task_type + tool_chain``."""
    chain = "|".join(str(t) for t in tool_chain if t)
    return _stable_hash({"task_type": task_type or "", "tool_chain": chain})


@dataclass
class TraceSummary:
    """Normalised view of a finished task execution."""

    task_type: str = "unknown"
    prompt: str = ""
    output: str = ""
    tool_chain: List[str] = field(default_factory=list)
    inputs: Mapping[str, Any] = field(default_factory=dict)
    prompt_version: str = "v1"
    duration_ms: int = 0
    tokens: int = 0
    output_schema: Mapping[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    status: str = "success"

    @classmethod
    def from_task_record(cls, task_record: Mapping[str, Any]) -> "TraceSummary":
        trace = task_record.get("trace") or {}
        return cls(
            task_type=str(task_record.get("task_type") or trace.get("task_type") or "unknown"),
            prompt=str(task_record.get("prompt") or trace.get("prompt") or ""),
            output=str(task_record.get("output") or trace.get("output") or ""),
            tool_chain=[str(t) for t in (trace.get("tool_chain") or [])],
            inputs=task_record.get("inputs") or {},
            prompt_version=str(task_record.get("prompt_version") or "v1"),
            duration_ms=int(task_record.get("duration_ms") or trace.get("duration_ms") or 0),
            tokens=int(task_record.get("tokens") or trace.get("tokens") or 0),
            output_schema=task_record.get("output_schema") or {},
            confidence=float(task_record.get("confidence") or 0.0),
            status=str(task_record.get("status") or "success"),
        )


@dataclass
class LearningRecord:
    """A distilled, promoted knowledge entry."""

    task_type: str
    summary: str
    tool_chain: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    confidence: float = 0.0
    embedding: Optional[List[float]] = None
    signature: str = ""
    occurrences: int = 1
    created_at: str = field(default_factory=_utcnow)

    def to_row(self) -> Dict[str, Any]:
        return {
            "signature": self.signature,
            "task_type": self.task_type,
            "summary": self.summary,
            "tool_chain": json.dumps(self.tool_chain),
            "tags": json.dumps(self.tags),
            "confidence": self.confidence,
            "embedding": json.dumps(self.embedding) if self.embedding else None,
            "occurrences": self.occurrences,
            "created_at": self.created_at,
        }


@dataclass
class CandidateRecord:
    """A single post-task candidate KB entry (staging table row)."""

    signature: str
    task_type: str
    inputs_hash: str
    prompt_version: str
    tool_chain: List[str]
    duration_ms: int
    tokens: int
    output_schema: Mapping[str, Any]
    confidence: float
    occurrences: int = 1
    total_duration_ms: int = 0
    total_tokens: int = 0
    first_seen: str = field(default_factory=_utcnow)
    last_seen: str = field(default_factory=_utcnow)

    @classmethod
