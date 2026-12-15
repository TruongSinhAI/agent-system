"""Feedback-weighted KB retrieval loop.

Retrieval attribution + confidence decay
========================================

Every task that consults the knowledge base records the IDs of the entries it
actually retrieved in the ``kb_retrieved`` field of its telemetry row
(``data/telemetry/tasks.jsonl``).  When the task outcome is later known, those
IDs are used to update the entry's reputation:

* ``success``            -> ``use_count += 1``, ``confidence *= 1.02`` (cap 1.0)
* ``soft_failure``       -> ``confidence *= 0.95`` (floor 0.1)
* ``unverified_success`` -> ``confidence *= 0.95`` (floor 0.1)
* ``failure``            -> no reputation change (hard failures are not
                            attributed to retrieval quality)

A weekly ``kb report`` section is emitted alongside the other weekly telemetry
sections; it lists entries whose ``confidence`` has dropped below 0.5 so a
human can review, rewrite, or delete them.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable, Mapping, Sequence

# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------

DATA_DIR = os.environ.get("KB_DATA_DIR", "data")
KB_DIR = os.path.join(DATA_DIR, "kb")
KB_ENTRIES_PATH = os.path.join(KB_DIR, "entries.jsonl")
TELEMETRY_DIR = os.path.join(DATA_DIR, "telemetry")
TASKS_PATH = os.path.join(TELEMETRY_DIR, "tasks.jsonl")

# --------------------------------------------------------------------------
# Reputation constants
# --------------------------------------------------------------------------

SUCCESS_MULTIPLIER = 1.02
SUCCESS_CAP = 1.0

PENALTY_MULTIPLIER = 0.95
PENALTY_FLOOR = 0.1

CONFIDENCE_REVIEW_THRESHOLD = 0.5

#: Task outcomes that penalise retrieved entries.
PENALISED_OUTCOMES = frozenset({"soft_failure", "unverified_success"})
#: Task outcomes that reward retrieved entries.
REWARDED_OUTCOMES = frozenset({"success"})

KB_RETRIEVED_FIELD = "kb_retrieved"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# JSONL helpers
# --------------------------------------------------------------------------

def _read_jsonl(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    rows: list[dict] = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                # Preserve forward/backward compatibility: skip malformed rows
                # rather than aborting a whole report.
                continue
    return rows


def _write_jsonl(path: str, rows: Iterable[Mapping]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True, ensure_ascii=False))
            fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def append_jsonl(path: str, row: Mapping) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True, ensure_ascii=False))
        fh.write("\n")


# --------------------------------------------------------------------------
# KB entries
# --------------------------------------------------------------------------

@dataclass
class KBEntry:
    id: str
    text: str = ""
    confidence: float = 0.5
    use_count: int = 0
    created_at: str = field(default_factory=lambda: _iso(_utcnow()))
    updated_at: str = field(default_factory=lambda: _iso(_utcnow()))

    @classmethod
    def from_row(cls, row: Mapping) -> "KBEntry":
        return cls(
            id=str(row["id"]),
            text=row.get("text", ""),
            confidence=float(row.get("confidence", 0.5)),
            use_count=int(row.get("use_count", 0)),
            created_at=row.get("created_at", _iso(_utcnow())),
            updated_at=row.get("updated_at", _iso(_utcnow())),
        )

    def to_row(self) -> dict:
        return {
            "id": self.id,
            "text": self.text,
            "confidence": round(self.confidence, 6),
            "use_count": self.use_count,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @property
    def needs_review(self) -> bool:
        return self.confidence < CONFIDENCE_REVIEW_THRESHOLD


class KBStore:
    """Durable store for KB entries and their reputation counters."""

    def __init__(self, path: str = KB_ENTRIES_PATH) -> None:
        self.path = path
        self._entries: dict[str, KBEntry] | None = None

    # -- loading ---------------------------------------------------------

    def load(self, force: bool = False) -> dict[str, KBEntry]:
        if force or self._entries is None:
            self._entries = {
                row["id"]: KBEntry.from_row(row)
                for row in _read_jsonl(self.path)
                if row.get("id")
            }
        return self._entries

    def all(self) -> list[KBEntry]:
        return sorted(self.load().values(), key=lambda e: e.id)

    def get(self, entry_id: str) -> KBEntry | None:
        return self.load().get(entry_id)

    def save(self) -> None:
        _write_jsonl(self.path, (e.to_row() for e in self.all()))

    # -- reputation ------------------------------------------------------

    def apply_outcome(self, entry_ids: Sequence[str], outcome: str) -> list[str]:
        """Apply a task outcome to every retrieved entry.

        Returns the IDs that were actually mutated.
        """
        entries = self.load()
        touched: list[str] = []
        now = _iso(_utcnow())

        for entry_id in entry_ids:
            entry = entries.get(entry_id)
            if entry is None:
                continue

            if outcome in REWARDED_OUTCOMES:
                entry.use_count += 1
                entry.confidence = min(SUCCESS_CAP, entry.confidence * SUCCESS_MULTIPLIER)
            elif outcome in PENALISED_OUTCOMES:
                entry.confidence = max(
                    PENALTY_FLOOR, entry.confidence * PENALTY_MULTIPLIER
                )
            else:
                # Unknown / neutral outcome: nothing to attribute.
                continue

            entry.updated_at = now
            touched.append(entry_id)

        if touched:
            self.save()
        return touched

    def low_confidence(self, threshold: float = CONFIDENCE_REVIEW_THRESHOLD) -> list[KBEntry]:
        return [e for e in self.all() if