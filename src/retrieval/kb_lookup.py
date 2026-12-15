"""Knowledge base retrieval instrumentation + weekly decay/archival.

Logs every retrieval call as {task_signature, matched_entry_ids, scores, accepted}
to logs/retrieval.jsonl. A weekly job decrements reuse_score on every entry and
moves entries with reuse_score < 1 and age > 30d to knowledge/archive.jsonl,
keeping the active KB dense and relevant.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

KB_PATH = Path("knowledge/active.jsonl")
ARCHIVE_PATH = Path("knowledge/archive.jsonl")
RETRIEVAL_LOG_PATH = Path("logs/retrieval.jsonl")
DECAY_INTERVAL = timedelta(days=7)
DECAY_STEP = 0.1
ARCHIVE_REUSE_THRESHOLD = 1.0
ARCHIVE_AGE = timedelta(days=30)
ACCEPT_THRESHOLD = 0.55


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def _append_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    _ensure_parent(path)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True, default=str) + "\n")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                entries.append(json.loads(line))
    return entries


@dataclass
class Entry:
    entry_id: str
    text: str
    reuse_score: float = 1.0
    created_at: datetime = field(default_factory=_utcnow)
    last_used_at: datetime = field(default_factory=_utcnow)

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> "Entry":
        return cls(
            entry_id=record["entry_id"],
            text=record.get("text", ""),
            reuse_score=float(record.get("reuse_score", 1.0)),
            created_at=_parse_ts(record.get("created_at")),
            last_used_at=_parse_ts(record.get("last_used_at")),
        )

    def to_record(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "text": self.text,
            "reuse_score": round(self.reuse_score, 4),
            "created_at": self.created_at.isoformat(),
            "last_used_at": self.last_used_at.isoformat(),
        }

    def age(self, now: datetime | None = None) -> timedelta:
        return (now or _utcnow()) - self.created_at


def _parse_ts(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if value:
        try:
            return datetime.fromisoformat(str(value))
        except ValueError:
            pass
    return _utcnow()


class KnowledgeBase:
    def __init__(self, path: Path = KB_PATH) -> None:
        self.path = path
        self.entries: dict[str, Entry] = {
            e.entry_id: e for e in map(Entry.from_record, _read_jsonl(path))
        }

    def upsert(self, entry: Entry) -> None:
        self.entries[entry.entry_id] = entry

    def save(self) -> None:
        _ensure_parent(self.path)
        tmp = self.path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            for entry in self.entries.values():
                fh.write(json.dumps(entry.to_record(), sort_keys=True) + "\n")
        os.replace(tmp, self.path)

    def touch(self, entry_ids: Iterable[str]) -> None:
        now = _utcnow()
        for entry_id in entry_ids:
            entry = self.entries.get(entry_id)
            if entry:
                entry.last_used_at = now


class Retrieval:
    """Scores candidates and logs every call to logs/retrieval.jsonl."""

    def __init__(
        self,
        kb: KnowledgeBase,
        scorer: Callable[[str, Sequence[Entry]], Sequence[float]] | None = None,
        accept_threshold: float = ACCEPT_THRESHOLD,
    ) -> None:
        self.kb = kb
        self.scorer = scorer or _default_scorer
        self.accept_threshold = accept_threshold

    def search(
        self,
        task_signature: str,
        query: str,
        top_k: int = 5,
        accepted: bool | None = None,
    ) -> list[Entry]:
        candidates = list(self.kb.entries.values())
        scores = list(self.scorer(query, candidates))
        ranked = sorted(
            zip(candidates, scores), key=lambda pair: pair[1], reverse=True
        )[:top_k]
        matched = [entry for entry, _ in ranked]
        match_scores = [score for _, score in ranked]

        if accepted is None:
            accepted = bool(match_scores) and match_scores[0] >= self.accept_threshold

        _append_jsonl(
            RETRIEVAL_LOG_PATH,
            {
                "task_signature": task_signature,
                "matched_entry_ids": [e.entry_id for e in matched],
                "scores": [round(s, 4) for s in match_scores],
                "accepted": accepted,
                "ts": _utcnow().isoformat(),
            },
        )

        if accepted:
            self.kb.touch([e.entry_id for e in matched])
            self.kb.save()

        return matched if accepted else []


def _default_scorer(query: str, candidates: Sequence[Entry]) -> list[float]:
    terms = {t for t in query.lower().split() if t}
    scores: list[float] = []
    for entry in candidates:
        text = entry.text.lower()
        hits = sum(1 for t in terms if t in text)
        density = hits / len(terms) if terms else 0.0
        scores.append(round(density * entry.reuse_score, 4))
    return scores


def decay_weekly(kb: KnowledgeBase, now: datetime | None = None) -> dict[str, int]:
    """Decrement reuse_score on every entry; archive stale, low-use entries."""
    now = now or _utcnow()
    archive_cutoff = now - ARCHIVE_AGE
    keep: dict[str, Entry] = {}
    archived: list[dict[str, Any]] = []

    for entry in kb.entries.values():
        entry.reuse_score = round(entry.reuse_score - DECAY_STEP, 4)
        if entry.reuse_score < ARCHIVE_REUSE_THRESHOLD and entry.created_at < archive_cutoff:
            archived.append(entry.to_record())
        else:
            keep[entry.entry_id] = entry

    kb.entries = keep
    kb.save()

    for record in archived:
        _append_jsonl(ARCHIVE_PATH, record)

    return {"decayed": len(kb.entries), "archived": len(archived)}


def maybe_decay(kb: KnowledgeBase, state_path: Path = Path("logs/.decay_state")) -> None:
    """Run decay_weekly only when a week has elapsed since the last run."""
    last_run = None
    if state_path.exists():
        last_run = _parse_ts(state_path.read_text().strip())
    now = _utcnow()
    if last_run is None or now - last_run >= DECAY_INTERVAL:
        decay_weekly(kb, now)
        _ensure_parent(state_path)
        state_path.write_text(now.isoformat(), encoding="utf-8")