#!/usr/bin/env python3
"""kb -- knowledge-base CLI (search / add / promote / stats / prune / export).

The `kb` group exposes six subcommands used both by operators and by the
agent runtime, all over the entry tree in `kb/entries/`, one JSON file per
entry:

    python -m src.cli kb search <query> [--kind run_pattern|rule|fact]
                             [--top-k 5] [--json]
        Rank the store against `<query>` and return the top-k entries,
        highest score first, each line carrying its `hit_count` and
        `signature`. `--kind` restricts the ranking to one entry kind.
        Ranking is hybrid: a BM25 pass over the indexed fields (body,
        tags, signature, tools) blended with a cosine pass over entry
        embeddings when an embedder is available. This is the read path
        the task planner calls before every run.

    python -m src.cli kb add <text> --signature <sig> [--kind run_pattern]
                             [--tools a,b] [--tags a,b] [--source <task_id>]
        Append one entry to the store. `<text>` is the rule body,
        `--signature <sig>` pins the prompt signature the entry was
        distilled from, `--kind` picks run_pattern|rule|fact, `--tools`
        and `--tags` take comma-separated lists, and `--source <task_id>`
        records the task the entry came from so provenance survives
        promotion. Entries added this way start as `candidate` with a
        zero hit count.

    python -m src.cli kb promote <entry_id> --kind rule [--signature <sig>]
        Promote a high-hit run pattern into a durable rule: the entry's
        kind is rewritten to `--kind`, its status moves from `candidate`
        to `promoted`, and the promotion is stamped with the current UTC
        time. Refuses to touch ids that are not on disk.

    python -m src.cli kb stats
        Print the total entry count, the per-kind breakdown, the top-10
        entries by hit_count, and the stale entries (untouched for more
        than 30 days).

    python -m src.cli kb prune --older-than 90d [--dry-run]
        Drop entries older than the given age. `--dry-run` prints the
        entries that would be removed and writes nothing; without it the
        removal is applied.

    python -m src.cli kb export --format json [--out <path>]
        Serialise the whole store. `--format json` (the only format today)
        writes a JSON array of entry objects, to `--out` or to stdout.

Wiring: `kb search` is called from the task planner, which injects the
top-3 matching prior trajectories into the prompt as `precedent` context
before the model is called. The group is registered by `register_kb()`
from the main argparse entrypoint in `src/cli/__main__.py`, alongside the
existing `run`, `plan`, and `doctor` commands.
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
STATS_TOP_N = 10
BM25_K1 = 1.5
BM25_B = 0.75
EMBEDDING_WEIGHT = 0.35
KINDS = ("run_pattern", "rule", "fact")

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
    kind: str = "run_pattern"
    status: str = "candidate"
    hits: int = 0
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    last_retrieved_at: Optional[str] = None
    promoted_at: Optional[str] = None

    def to_json(self) -> dict:
        return {
            "id": self.id,
            "text": self.text,
            "tags": self.tags,
            "tools": self.tools,
            "signature": self.signature,
            "source": self.source,
            "kind": self.kind,
            "status": self.status,
            "hits": self.hits,
            "created_at": self.created_at,
            "last_retrieved_at": self.last_retrieved_at,
            "promoted_at": self.promoted_at,
        }

    @classmethod
    def from_json(cls, raw: dict) -> "Entry":
        kind = raw.get("kind", "run_pattern")
        return cls(
            id=raw["id"],
            text=raw["text"],
            tags=list(raw.get("tags", [])),
            tools=list(raw.get("tools", [])),
            signature=raw.get("signature"),
            source=raw.get("source"),
            kind=kind if kind in KINDS else "run_pattern",
            status=raw.get("status", "candidate"),
            hits=int(raw.get("hits", 0)),
            created_at=raw.get("created_at", ""),
            last_retrieved_at=raw.get("last_retrieved_at"),
            promoted_at=raw.get("promoted_at"),
        )

    @property
    def hit_count(self) -> int:
        return self.hits

    def indexed_text(self) -> str:
        return " ".join([self.text, " ".join(self.tags), " ".join(self.tools),
                         self.signature or ""])

    def age(self, now: Optional[datetime] = None) -> timedelta:
        now = now or datetime.now(timezone.utc)
        try:
            created = datetime.fromisoformat(self.created_at)
        except ValueError:
           