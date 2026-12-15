```python
"""src/core/knowledge/distiller.py

Post-task knowledge distillation.

Runs after every *successful* task.  It extracts the reusable shape of the work
that was just performed --

    (task_signature, inputs, resolved steps, tools/APIs used,
     artifacts produced, elapsed time)

-- and writes a structured entry into the knowledge base using the contract:

    {
      "id":             str,
      "signature_hash": str,
      "domain":         str,
      "procedure":      [str, ...],
      "tool_calls":     [str, ...],
      "outcome":        str,
      "tokens_used":    int,
      "created_at":     str,   # ISO-8601, UTC
      "hit_count":      int
    }

A `should_distill()` guard keeps the base small and meaningful:

  * trivial tasks (<= TRIVIAL_MAX_STEPS resolved steps, no tools, no
    artifacts, sub-second) are skipped;
  * a signature already present in the base is skipped unless the pattern has
    actually recurred (occurrences >= REPEAT_THRESHOLD), in which case the
    existing entry is merged and its `hit_count` bumped;
  * novel signatures are always stored.

Lifecycle wiring (src/core/runner.py)::

    from src.core.knowledge.distiller import on_task_complete

    class Runner:
        ...
        def on_task_complete(self, task, result):
            if not result.success:
                return                      # only successful tasks are distilled
            on_task_complete(
                task=task,
                result=result,
                store=self.knowledge_base,
                distiller=self.distiller,
                elapsed_s=result.elapsed_s,
            )

Distillation is best-effort: any internal failure is logged and swallowed so it
can never break the task pipeline.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "KnowledgeEntry",
    "TaskDistillation",
    "TaskDistiller",
    "on_task_complete",
    "should_distill",
]

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Tunables
# --------------------------------------------------------------------------- #

TRIVIAL_MAX_STEPS = 2
REPEAT_THRESHOLD = 2
MAX_ENTRIES = 10_000
FLUSH_EVERY = 25
ENTRIES_DIRNAME = "entries"


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #


@dataclass
class KnowledgeEntry:
    """A single distilled record, serialised 1:1 to JSON on disk."""

    id: str
    created_at: str
    task_type: str
    signature: str
    tools: List[str] = field(default_factory=list)
    latency_ms: int = 0
    tokens: int = 0
    retries: int = 0
    outcome: str = "success"
    notes: str = ""
    access_count: int = 0

    def to_json(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "created_at": self.created_at,
            "task_type": self.task_type,
            "signature": self.signature,
            "tools": list(self.tools),
            "latency_ms": int(self.latency_ms),
            "tokens": int(self.tokens),
            "retries": int(self.retries),
            "outcome": self.outcome,
            "notes": self.notes,
        }

    @classmethod
    def from_json(cls, payload: Mapping[str, Any]) -> "KnowledgeEntry":
        return cls(
            id=str(payload.get("id") or uuid.uuid4().hex),
            created_at=str(payload.get("created_at") or _now_iso()),
            task_type=str(payload.get("task_type") or "unknown"),
            signature=str(payload.get("signature") or ""),
            tools=[str(t) for t in payload.get("tools") or []],
            latency_ms=int(payload.get("latency_ms") or 0),
            tokens=int(payload.get("tokens") or 0),
            retries=int(payload.get("retries") or 0),
            outcome=str(payload.get("outcome") or "success"),
            notes=str(payload.get("notes") or ""),
            access_count=int(payload.get("access_count") or 0),
        )


@dataclass
class TaskDistillation:
    """Raw observations pulled off a completed task, pre-normalisation."""

    task_type: str
    input_signature: str
    tool_chain_used: Sequence[str] = ()
    duration_ms: int = 0
    token_cost: int = 0
    retry_count: int = 0
    final_output_hash: str = ""
    outcome: str = "success"
    notes: str = ""


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _slug(value: str, limit: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:limit] or "entry"


def _safe_write(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# Distiller
# --------------------------------------------------------------------------- #


class TaskDistiller:
    """Post-task hook that distils completed tasks into the knowledge base.

    Entries are buffered in memory and written in batches of :data:`FLUSH_EVERY`
    (or on :meth:`flush`) so that a task never pays per-task disk I/O.  The base
    is capped at :data:`MAX_ENTRIES` records; overflow evicts the least
    recently accessed entries first.
    """

    def __init__(
        self,
        root: str | os.PathLike = "knowledge",
        *,
        max_entries: int = MAX_ENTRIES,
        flush_every: int = FLUSH_EVERY,
    ) -> None:
        self.root = Path(root)
        self.entries_dir = self.root / ENTRIES_DIRNAME
        self.max_entries = int(max_entries)
        self.flush_every = int(flush_every)

        self._lock = threading.RLock()
        self._entries: Dict[str, KnowledgeEntry] = {}
        self._pending: List[KnowledgeEntry] = []

    # -- hook ------------------------------------------------------------ #

    def on_complete(self, distillation: TaskDistillation) -> Optional[KnowledgeEntry]:
        """Called from the task executor's ``on_complete`` callback."""
        try:
            entry = self._record(distillation)
        except Exception:  # best-effort: never break the task pipeline
            log.exception("distillation failed for %s", distillation.task_type)
            return None
        if entry is not None and len(self._pending) >= self.flush_every:
            self.flush()
        return entry

    # -- core ------------------------------------------------------------- #

    def _record(self, d: TaskDistillation) -> Optional[KnowledgeEntry]:
        signature = d.input_signature or hashlib.sha256(
            json.dumps(
                [d.task_type, list(d.tool_chain_used)], sort_keys=True, default=str
            ).encode("utf-8")
        ).hexdigest()

        with self._lock:
            existing = self._entries.get(signature)
            if existing is not None:
                existing.access_count += 1
                existing.latency_ms = max(existing.latency_ms, d.duration_ms)
                existing.tokens += d.token_cost
                existing.retries += d.retry_count
                for tool in d.tool_chain_used:
                    if tool not in existing.tools:
                        existing.tools.append(tool)
                self._pending.append(existing)
                return existing

            entry = KnowledgeEntry(
                id=uuid.uuid4().hex,
                created_at=_now_iso(),
                task_type=d.task_type