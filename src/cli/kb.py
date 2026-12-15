#!/usr/bin/env python3
"""kb -- knowledge-base CLI (search / add / stats / prune).

The `kb` group exposes four subcommands used both by operators and by the
agent runtime, all over the entry tree in `kb/entries/`, one JSON file per
entry:

    python -m src.cli kb search <query> [--top-k 5] [--json]
        Rank the store against `<query>` and return the top-k entries,
        highest score first. Ranking is hybrid: a BM25 pass over the
        indexed fields (body, tags, signature, tools) blended with a
        cosine pass over entry embeddings when an embedder is available.
        This is the read path the task planner calls before every run.

    python -m src.cli kb add <text> --signature <sig> [--tools a,b]
                             [--tags a,b] [--source <task_id>]
        Append one entry to the store. `<text>` is the rule body,
        `--signature <sig>` pins the prompt signature the entry was
        distilled from, `--tools` and `--tags` take comma-separated lists,
        and `--source <task_id>` records the task the entry came from so
        provenance survives promotion. Entries added this way start as
        `candidate` with a zero hit count.

    python -m src.cli kb stats
        Print the entry count, the most-retrieved signatures, and the
        stale entries (untouched for more than 30 days).

    python -m src.cli kb prune --older-than 90d [--dry-run]
        Drop entries older than the given age. `--dry-run` prints the
        entries that would be removed and writes nothing; without it the
        removal is applied.

Wiring: `kb search` is called from the task planner, which injects the
top-3 matching prior trajectories into the prompt as `precedent` context
before the model is called.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Sequence

ENTRY_DIR = Path("kb/entries")
TOP_K_DEFAULT = 5
PRECEDENT_TOP_K = 3
STALE_AFTER_DAYS = 30
BM25_K1 = 1.5
BM25_B = 0.75
EMBEDDING_WEIGHT = 0.35

# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------
@dataclass
class Entry:
    id: str
    text: str
    tags: List[str] = field(default_factory=list)
    tools: List[str] = field(default_factory=list)
    signature: Optional[str] = None
    source: Optional[str] = None
    status: str = "candidate"
    hits: int = 0
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    last_retrieved_at: Optional[str] = None

    def to_json(self) -> dict:
        return {
            "id": self.id,
            "text": self.text,
            "tags": self.tags,
            "tools": self.tools,
            "signature": self.signature,
            "source": self.source,
            "status": self.status,
            "hits": self.hits,
            "created_at": self.created_at,
            "last_retrieved_at": self.last_retrieved_at,
        }

    @classmethod
    def from_json(cls, raw: dict) -> "Entry":
        return cls(
            id=raw["id"],
            text=raw["text"],
            tags=list(raw.get("tags", [])),
            tools=list(raw.get("tools", [])),
            signature=raw.get("signature"),
            source=raw.get("source"),
            status=raw.get("status", "candidate"),
            hits=int(raw.get("hits", 0)),
            created_at=raw.get("created_at", ""),
            last_retrieved_at=raw.get("last_retrieved_at"),
        )

    def indexed_text(self) -> str:
        return " ".join([self.text, " ".join(self.tags), " ".join(self.tools),
                         self.signature or ""])

    def age(self, now: Optional[datetime] = None) -> timedelta:
        now = now or datetime.now(timezone.utc)
        try:
            created = datetime.fromisoformat(self.created_at)
        except ValueError:
            return timedelta(0)
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return now - created


def load_entries(entry_dir: Path = ENTRY_DIR) -> List[Entry]:
    if not entry_dir.is_dir():
        return []
    out: List[Entry] = []
    for path in sorted(entry_dir.glob("*.json")):
        try:
            out.append(Entry.from_json(json.loads(path.read_text())))
        except (json.JSONDecodeError, KeyError):
            continue
    return out


def save_entry(entry: Entry, entry_dir: Path = ENTRY_DIR) -> Path:
    entry_dir.mkdir(parents=True, exist_ok=True)
    path = entry_dir / f"{entry.id}.json"
    path.write_text(json.dumps(entry.to_json(), indent=2, sort_keys=True))
    return path


def delete_entry(entry: Entry, entry_dir: Path = ENTRY_DIR) -> None:
    path = entry_dir / f"{entry.id}.json"
    if path.exists():
        path.unlink()


# --------------------------------------------------------------------------
# ranking: BM25 + optional embedding hybrid
# --------------------------------------------------------------------------
_TOKEN = re.compile(r"[a-z0-9_]+")


def _tokens(text: str) -> List[str]:
    return _TOKEN.findall(text.lower())


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))