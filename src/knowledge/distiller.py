"""src/core/knowledge/distiller.py

Post-task knowledge distillation.

Runs after every *successful* task.  It extracts the reusable shape of the work
that was just performed and appends a structured record to the knowledge base:

    {
      "task_id":           str,
      "intent":            str,
      "tool_sequence":     [str, ...],
      "inputs_hash":       str,
      "duration_ms":       int,
      "tokens":            int,
      "resolution_notes":  str,
      "reusable_pattern":  str,
      "hit_count":         int,
      "created_at":        str,   # ISO-8601, UTC
      "last_used":         str    # ISO-8601, UTC
    }

Deduplication is semantic, not exact: a candidate is compared against every
stored record with a bag-of-words cosine similarity over
``intent + tool_sequence``.  Anything above :data:`SIMILARITY_THRESHOLD` (0.92)
is treated as the same pattern and *merged* into the existing entry -- its
``hit_count`` is incremented, ``last_used`` is stamped, and the timing/token
counters and tool chain are folded in.  Below the threshold the record is
appended as a brand new entry.

Public API::

    distiller = TaskDistiller("knowledge")
    kb_entry_id = distiller.ingest(task_result)   # -> str, the entry id

Lifecycle wiring (src/core/runner.py)::

    from src.core.knowledge.distiller import on_task_complete

    class Runner:
        ...
        def _on_task_complete(self, task, result):
            if not result.success:
                return                      # only successful tasks are distilled
            on_task_complete(task_result=result, store=self.knowledge_base,
                             distiller=self.distiller)

Distillation is best-effort: any internal failure is logged and swallowed so it
can never break the task pipeline.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import threading
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "KnowledgeEntry",
    "TaskDistiller",
    "cosine_similarity",
    "on_task_complete",
]

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Tunables
# --------------------------------------------------------------------------- #

SIMILARITY_THRESHOLD = 0.92
MAX_ENTRIES = 10_000
FLUSH_EVERY = 25
ENTRIES_DIRNAME = "entries"
NOTES_LIMIT = 8


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #


@dataclass
class KnowledgeEntry:
    """A single distilled record, serialised 1:1 to JSON on disk."""

    id: str
    task_id: str
    intent: str
    tool_sequence: List[str] = field(default_factory=list)
    inputs_hash: str = ""
    duration_ms: int = 0
    tokens: int = 0
    resolution_notes: str = ""
    reusable_pattern: str = ""
    hit_count: int = 1
    created_at: str = ""
    last_used: str = ""

    def to_json(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "intent": self.intent,
            "tool_sequence": list(self.tool_sequence),
            "inputs_hash": self.inputs_hash,
            "duration_ms": int(self.duration_ms),
            "tokens": int(self.tokens),
            "resolution_notes": self.resolution_notes,
            "reusable_pattern": self.reusable_pattern,
            "hit_count": int(self.hit_count),
            "created_at": self.created_at,
            "last_used": self.last_used,
        }

    @classmethod
    def from_json(cls, payload: Mapping[str, Any]) -> "KnowledgeEntry":
        now = _now_iso()
        return cls(
            id=str(payload.get("id") or uuid.uuid4().hex),
            task_id=str(payload.get("task_id") or ""),
            intent=str(payload.get("intent") or "unknown"),
            tool_sequence=[str(t) for t in payload.get("tool_sequence") or []],
            inputs_hash=str(payload.get("inputs_hash") or ""),
            duration_ms=int(payload.get("duration_ms") or 0),
            tokens=int(payload.get("tokens") or 0),
            resolution_notes=str(payload.get("resolution_notes") or ""),
            reusable_pattern=str(payload.get("reusable_pattern") or ""),
            hit_count=max(1, int(payload.get("hit_count") or 1)),
            created_at=str(payload.get("created_at") or now),
            last_used=str(payload.get("last_used") or now),
        )


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _slug(value: str, limit: int = 48) ->