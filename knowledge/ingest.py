```python
"""Automatic knowledge-base writer for task execution.

A single record is extracted at the end of every successful task:

    (task_type, normalized_intent, tool_sequence, params, duration, output_hash)

and upserted into the knowledge store, keyed by intent similarity.

Also provides:
  * ``KnowledgeBase.ingest(record)``  -- the upsert entry point
  * ``consolidate()``                 -- nightly clustering / promotion job
  * ``backfill_today()``              -- seeds the store from today's task log
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

KB_PATH = Path(os.environ.get("KB_PATH", "knowledge/kb.json"))
TASK_LOG = Path(os.environ.get("TASK_LOG", "logs/tasks.jsonl"))
SIMILARITY_THRESHOLD = float(os.environ.get("KB_SIMILARITY", "0.86"))
VERIFIED_THRESHOLD = int(os.environ.get("KB_VERIFIED_AT", "3"))


# --------------------------------------------------------------------------
# intent normalization
# --------------------------------------------------------------------------

_STOPWORDS = {
    "a", "an", "the", "to", "for", "of", "and", "or", "on", "in", "with",
    "please", "me", "my", "it", "this", "that", "do", "does", "can", "you",
}


def normalize_intent(text: str) -> str:
    """Reduce free-form task text to a stable, comparable intent key."""
    text = (text or "").lower()
    text = re.sub(r"[^a-z0-9\s\-_/]", " ", text)
    tokens = [t for t in text.split() if t not in _STOPWORDS]
    return " ".join(tokens).strip()


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


# --------------------------------------------------------------------------
# record
# --------------------------------------------------------------------------


@dataclass
class KBRecord:
    task_type: str
    normalized_intent: str
    tool_sequence: List[str]
    params: Dict[str, Any]
    duration: float
    output_hash: str
    seen: int = 1
    status: str = "candidate"          # candidate | verified
    first_seen: str = field(default_factory=lambda: _now())
    last_seen: str = field(default_factory=lambda: _now())
    cluster_id: Optional[str] = None

    def key(self) -> str:
        return self.output_hash

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "KBRecord":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def extract_record(task: Dict[str, Any]) -> KBRecord:
    """Pull the six KB fields out of a completed task record."""
    return KBRecord(
        task_type=str(task.get("task_type", "unknown")),
        normalized_intent=normalize_intent(task.get("intent", "")),
        tool_sequence=[str(t) for t in task.get("tools", [])],
        params=dict(task.get("params", {})),
        duration=float(task.get("duration", 0.0)),
        output_hash=str(task.get("output_hash") or _hash(task.get("output"))),
    )


def _hash(value: Any) -> str:
    return hashlib.sha1(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


# --------------------------------------------------------------------------
# store
# --------------------------------------------------------------------------


class KnowledgeBase:
    """JSON-backed knowledge store keyed by intent similarity."""

    def __init__(self, path: Path = KB_PATH):
        self.path = Path(path)
        self.records: Dict[str, KBRecord] = {}
        self.index: Dict[str, List[str]] = defaultdict(list)   # intent -> record ids
        self._load()

    # -- persistence -------------------------------------------------------

    def _load(self) -> None:
        if not self.path.exists():
            return
        raw = json.loads(self.path.read_text() or "{}")
        for rid, d in raw.get("records", {}).items():
            rec = KBRecord.from_dict(d)
            self.records[rid] = rec
            self.index[rec.normalized_intent].append(rid)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at": _now(),
            "records": {rid: r.to_dict() for rid, r in self.records.items()},
            "index": {k: v for k, v in self.index.items() if v},
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True))
        tmp.replace(self.path)

    # -- write path --------------------------------------------------------

    def ingest(self, record: KBRecord) -> str:
        """Upsert one extracted record.

        Matches against existing entries whose normalized intent is at least
        ``SIMILARITY_THRESHOLD`` similar; a match increments ``seen`` and
        refreshes ``last_seen``, otherwise a new entry is created.
        """
        if not record.normalized_intent:
            return ""

        existing = self._match(record.normalized_intent)
        if existing is not None:
            existing.seen += 1
            existing.last_seen = _now()
            existing.duration = round(
                (existing.duration * (existing.seen - 1) + record.duration) / existing.seen, 3
            )
            if existing.status != "verified" and existing.seen >= VERIFIED_THRESHOLD:
                existing.status = "verified"
            rid = existing.key()
        else:
            self.records[record.key()] = record
            rid = record.key()

        self.index[record.normalized_intent].append(rid)
        self.save()
        return rid

    def _match(self, intent: str) -> Optional[KBRecord]:
        best: Optional[KBRecord] = None
        best_score = 0.0
        for rec in self.records.values():
            score = similarity(intent, rec.normalized_intent)
            if score > best_score:
                best_score, best = score, rec
        return best if best_score >= SIMILARITY_THRESHOLD else None

    # -- read path ---------------------------------------------------------

    def lookup(self, intent: str, limit: int = 5) -> List[KBRecord]:
        scored = sorted(
            ((similarity(intent, r.normalized_intent), r) for r in self.records.values()),
            key=lambda p: p[0],
            reverse=True,
        )
        return [r for s, r in scored[:limit] if s >= SIMILARITY_THRESHOLD]

    def __len__(self) -> int:
        return len(self.records)


# --------------------------------------------------------------------------
# nightly consolidation
# --------------------------------------------------------------------------


def consolidate(kb: Optional[KnowledgeBase] = None) -> Dict[str, Any]:
    """Cluster duplicates, promote frequent entries, rewrite the KB index.

    Runs nightly. Entries seen ``>= VERIFIED_THRESHOLD`` times become
    ``verified``; near-duplicate intents are grouped under a shared
    ``cluster_id`` and the index is rewritten from scratch.
    """
    kb = kb or KnowledgeBase()
    clusters: List[Tuple[str, List[KBRecord]]] = []

    for rec in sorted(kb.records.values(), key=lambda r: r.normalized_intent):
        placed = False
