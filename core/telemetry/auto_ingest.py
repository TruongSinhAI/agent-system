```python
"""Post-task ingestion hook.

``ingest_task(task_record)`` is registered as a post-task hook and runs
automatically after every task finishes, whether it succeeded or failed.

  * success -> the reusable artifacts of the run (the prompt template that was
    used, the tool sequence, the resolved parameters and the duration) are
    extracted and staged as *candidate* memory entries at confidence = 0.5.

  * failure -> a ``lesson`` entry is written containing the error class, a
    normalised stack-trace signature, the retry / remediation path that was
    attempted and the eventual fix.

Candidates are promoted to confidence = 0.9 once they have been reused
successfully by 3 independent tasks, and demoted once 2 independent outcomes
contradict them.
"""

from __future__ import annotations

import hashlib
import logging
import time
import traceback
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

CANDIDATE_CONFIDENCE = 0.5
PROMOTED_CONFIDENCE = 0.9
DEMOTED_CONFIDENCE = 0.2
RETIRED_CONFIDENCE = 0.0

PROMOTE_AFTER_REUSES = 3          # independent successful reuses
DEMOTE_AFTER_CONTRADICTIONS = 2   # independent contradicting outcomes

ARTIFACT_KINDS = ("prompt_template", "tool_sequence", "resolved_params", "duration")


# ---------------------------------------------------------------------------
# Entry model
# ---------------------------------------------------------------------------


@dataclass
class MemoryEntry:
    """A single unit of learned knowledge."""

    id: str
    kind: str                      # one of ARTIFACT_KINDS, or "lesson"
    payload: Dict[str, Any]
    confidence: float = CANDIDATE_CONFIDENCE
    status: str = "candidate"      # candidate | promoted | demoted | retired

    # Reuse bookkeeping.  ``reused_by`` holds *task* ids so that repeated
    # retries inside one task do not count as independent reuses.
    reused_by: List[str] = field(default_factory=list)
    contradicted_by: List[str] = field(default_factory=list)

    source_task: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    # -- derived views ----------------------------------------------------
    @property
    def reuse_count(self) -> int:
        return len(set(self.reused_by))

    @property
    def contradiction_count(self) -> int:
        return len(set(self.contradicted_by))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "payload": dict(self.payload),
            "confidence": self.confidence,
            "status": self.status,
            "reuse_count": self.reuse_count,
            "contradiction_count": self.contradiction_count,
            "source_task": self.source_task,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


class MemoryStore:
    """Minimal append-only store keyed by entry id, with signature index."""

    def __init__(self) -> None:
        self._entries: Dict[str, MemoryEntry] = {}
        self._by_signature: Dict[Tuple[str, str], List[str]] = {}

    def put(self, entry: MemoryEntry) -> MemoryEntry:
        self._entries[entry.id] = entry
        key = (entry.kind, str(entry.payload.get("signature", "")))
        self._by_signature.setdefault(key, []).append(entry.id)
        return entry

    def get(self, entry_id: str) -> Optional[MemoryEntry]:
        return self._entries.get(entry_id)

    def find_by_signature(self, kind: str, signature: str) -> List[MemoryEntry]:
        ids = self._by_signature.get((kind, signature), [])
        return [self._entries[i] for i in ids if i in self._entries]

    def all(self) -> List[MemoryEntry]:
        return list(self._entries.values())

    def candidates(self, kind: Optional[str] = None) -> List[MemoryEntry]:
        out = [e for e in self._entries.values() if e.status == "candidate"]
        return [e for e in out if kind is None or e.kind == kind]


STORE = MemoryStore()


# ---------------------------------------------------------------------------
# Normalisation helpers
# ---------------------------------------------------------------------------


def _task_id(task_record: Mapping[str, Any]) -> str:
    for key in ("task_id", "id", "run_id", "trace_id"):
        value = task_record.get(key)
        if value:
            return str(value)
    return uuid.uuid4().hex


def _stable_hash(value: Any) -> str:
    blob = repr(value).encode("utf-8", "replace")
    return hashlib.sha1(blob).hexdigest()[:16]


def _tool_sequence(task_record: Mapping[str, Any]) -> List[str]:
    raw = (
        task_record.get("tool_sequence")
        or task_record.get("tools")
        or task_record.get("steps")
        or []
    )
    seq: List[str] = []
    for step in raw:
        if isinstance(step, str):
            seq.append(step)
        elif isinstance(step, Mapping):
            name = step.get("tool") or step.get("name") or step.get("tool_name")
            if name:
                seq.append(str(name))
    return seq


def