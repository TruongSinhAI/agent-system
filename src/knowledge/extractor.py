```python
"""Post-task learning pipeline.

After every task completes, an extractor turns the task record into a
structured `KnowledgeEntry` which is:

  1. appended to ``data/knowledge_base/entries.jsonl`` (JSONL, one entry/line),
  2. indexed into a SQLite FTS5 table at ``data/knowledge_base/index.db`` for
     keyword + tag retrieval,
  3. kept bounded by an LRU-by-recency eviction policy (max 5000 entries) so the
     knowledge base compounds without unbounded growth.

Typical use::

    from learning.pipeline import LearningPipeline

    pipeline = LearningPipeline()

    def on_task_done(task):
        pipeline.learn(task)          # extract -> persist -> index -> evict

    pipeline.recall("refactor sql migrations", tags=["sql"], limit=5)
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_KB_DIR = Path(os.environ.get("KB_DIR", "data/knowledge_base"))
ENTRIES_FILENAME = "entries.jsonl"
INDEX_FILENAME = "index.db"

#: Hard ceiling on stored entries.  Beyond this the least-recently-used
#: (by `last_used_ms`, falling back to `created_ms`) entries are evicted.
MAX_ENTRIES = int(os.environ.get("KB_MAX_ENTRIES", 5000))

#: Eviction is performed in batches so we do not rewrite the JSONL on every
#: single insert once the base is large.
EVICTION_BATCH = int(os.environ.get("KB_EVICTION_BATCH", 256))

FTS_TABLE = "knowledge_fts"
META_TABLE = "knowledge_meta"


# --------------------------------------------------------------------------- #
# The knowledge entry
# --------------------------------------------------------------------------- #

#: Canonical field order for the emitted JSON object.
ENTRY_FIELDS: Sequence[str] = (
    "id",
    "task_type",
    "pattern_used",
    "tool_chain",
    "duration_ms",
    "tokens",
    "outcome_grade",
    "reusable_rule",
    "tags",
    "created_ms",
    "last_used_ms",
    "use_count",
    "source_task_id",
)


@dataclass
class KnowledgeEntry:
    """Structured, durable record of what was learned from one task."""

    id: str
    task_type: str
    pattern_used: str
    tool_chain: List[str]
    duration_ms: int
    tokens: int
    outcome_grade: str
    reusable_rule: str
    tags: List[str] = field(default_factory=list)

    # Bookkeeping (recency/LRU + provenance).  Not part of the "learning"
    # payload but persisted so eviction and retrieval are possible.
    created_ms: int = 0
    last_used_ms: int = 0
    use_count: int = 0
    source_task_id: Optional[str] = None

    # ---------------------------------------------------------------- #
    # Construction helpers
    # ---------------------------------------------------------------- #
    @classmethod
    def new(
        cls,
        *,
        task_type: str,
        pattern_used: str,
        tool_chain: Iterable[str] = (),
        duration_ms: int = 0,
        tokens: int = 0,
        outcome_grade: str = "ungraded",
        reusable_rule: str = "",
        tags: Iterable[str] = (),
        source_task_id: Optional[str] = None,
        entry_id: Optional[str] = None,
        now_ms: Optional[int] = None,
    ) -> "KnowledgeEntry":
        stamp = int(now_ms if now_ms is not None else time.time() * 1000)
        return cls(
            id=entry_id or uuid.uuid4().hex,
            task_type=str(task_type or "unknown"),
            pattern_used=str(pattern_used or ""),
            tool_chain=_clean_str_list(tool_chain),
            duration_ms=int(duration_ms or 0),
            tokens=int(tokens or 0),
            outcome_grade=_normalize_grade(outcome_grade),
            reusable_rule=str(reusable_rule or "").strip(),
            tags=_clean_str_list(tags),
            created_ms=stamp,
            last_used_ms=stamp,
            use_count=0,
            source_task_id=source_task_id,
        )

    # ---------------------------------------------------------------- #
    # Serialisation
    # ---------------------------------------------------------------- #
    def to_dict(self) -> Dict[str, Any]:
        raw = asdict(self)
        # Stable key order + no surprises for downstream consumers.
        ordered: Dict[str, Any] = {k: raw[k] for k in ENTRY_FIELDS if k in raw}
        for k, v in raw.items():
            ordered.setdefault(k, v)
        return ordered

    def to_json_line(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "KnowledgeEntry":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        kwargs: Dict[str, Any] = {}
        for key, value in data.items():
            if key not in known:
                continue
            if key == "tool_chain":
                kwargs[key] = _clean_str_list(value)
            elif key == "tags":
                kwargs[key] = _clean_str_list(value)
            elif key in ("duration_ms", "tokens", "created_ms", "last_used_ms", "use_count"):
                kwargs[key] = int(value or 0)
            else:
                kwargs[key] = value
        kwargs.setdefault("id", uuid.uuid4().hex)
        kwargs.setdefault("task_type", "unknown")
        kwargs.setdefault("outcome_grade", "ungraded")
        if not kwargs.get("created_ms"):
            kwargs["created_ms"] = int(time.time() * 1000)
        if not kwargs.get("last_used_ms"):
            kwargs["last_used_ms"] = kwargs["created_ms"]
        return cls(**kwargs)

    @classmethod
    def from_json_line(cls, line: str) -> "KnowledgeEntry":
        return cls.from_dict(json.loads(line))

    # ---------------------------------------------------------------- #
    # Retrieval helpers
    # ---------------------------------------------------------------- #
    @property
    def recency(self) -> int:
        """Recency key used by the LRU policy."""
        return max(self.last_used_ms or 0, self.created_ms or 0)

    @property
    def searchable_text(self) -> str:
        """Flat text blob fed to the FTS index."""
        parts = [
            self.task_type,
            self.pattern_used,
            " ".join(self.tool_chain),
            self.reusable_rule,
            " ".join(self.tags),
            self.outcome_grade,
        ]
        return "\n".join(p for p in parts if p)

    def touch(self, now_ms: Optional[int] = None) -> None:
        """Mark this entry as recently used (LRU bump)."""
        self.last_used_ms = int(now_ms if now_ms is not None else time.time() * 1000)
        self.use_count = int(self.use_count or 0) + 1


# --------------------------------------------------------------------------- #
# Small normalisation utilities
# --------------------------------------------------------------------------- #

_GRADE_ALIASES = {
    "success": "a", "succeeded": "a", "ok": "a", "pass": "a", "passed": "a",
    "partial": "c", "partial_success": "c", "degraded": "c",
    "failure": "f", "failed": "f", "error": "f", "fail": "f",
}


def _normalize_grade(grade: Any) -> str:
    g = str(grade or "ungraded").strip().lower()
    return _GRADE_ALIASES.get(g, g)


def _clean_str_list(values: Any) -> List[str]:
    if values is None:
        return []
    if isinstance(values, (str, bytes)):
        values = [values]
    out: List[str] = []
    seen = set()
    for v in values:
        s = str(v).strip()
        if not s:
            continue
        key = s.lower()
       