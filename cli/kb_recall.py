kb — knowledge-base CLI and prompt-assembler retrieval hook.

Provides:

  * ``kb recall <query> [--top-k 5] [--min-count 2] [--inject]``
        BM25 + embedding hybrid retrieval over ``knowledge/base.jsonl``; prints
        the top-k matching prior tasks with their outcome and aggregate count.
        With ``--inject``, the results are prepended to the next task prompt as
        a ``RELEVANT PRECEDENTS`` block.

  * ``kb stats``
        Print entry count, growth rate, and the 10 most-retrieved entries.

  * ``retrieval_hook(prompt, query)``
        Called by ``prompts/assembler.py`` before each task; injects a
        ``## Prior successful approaches`` block when the best match meets
        the minimum score.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

KB_HOME = Path(os.environ.get("KB_HOME", Path.home() / ".kb"))
ENTRIES_PATH = KB_HOME / "entries.json"
HOOK_STATS_PATH = KB_HOME / "hook_stats.json"
PENDING_INJECT_PATH = KB_HOME / "pending_inject.md"

KB_BASE_PATH = Path(
    os.environ.get("KB_BASE", Path.cwd() / "knowledge" / "base.jsonl")
)

DEFAULT_K = 5
DEFAULT_MIN_SCORE = 0.7
DEFAULT_TOP_K = 5
DEFAULT_MIN_COUNT = 2

EMBED_DIM = 128
BM25_K1 = 1.5
BM25_B = 0.75
HYBRID_BM25_WEIGHT = 0.6
HYBRID_EMBED_WEIGHT = 0.4

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    """a an and are as at be but by for if in into is it no not of on or so the
    then there these they this to was were what when which who will with you
    your how do does did i we""".split()
)


def _tokenize(text: str) -> List[str]:
    return [t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOPWORDS]


@dataclass
class Entry:
    id: str
    query: str
    approach: str
    outcome: str = ""
    tags: List[str] = None  # type: ignore[assignment]
    score: float = 0.0
    uses: int = 0
    created: float = 0.0
    count: int = 1
    retrieved: int = 0

    def __post_init__(self) -> None:
        if self.tags is None:
            self.tags = []
        if not self.created:
            self.created = time.time()

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Entry":
        return cls(
            id=str(raw.get("id", "")),
            query=str(raw.get("query", "")),
            approach=str(raw.get("approach", "")),
            outcome=str(raw.get("outcome", "")),
            tags=list(raw.get("tags", []) or []),
            score=float(raw.get("score", 0.0) or 0.0),
            uses=int(raw.get("uses", 0) or 0),
            created=float(raw.get("created", 0.0) or 0.0),
            count=int(raw.get("count", 1) or 1),
            retrieved=int(raw.get("retrieved", 0) or 0),
        )


class KBStore:
    """JSON-backed store of knowledge entries."""

    def __init__(self, path: Path = ENTRIES_PATH) -> None:
        self.path = path
        self.entries: List[Entry] = []

    def load(self) -> "KBStore":
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                raw = []
            self.entries = [Entry.from_dict(r) for r in raw]
        return self

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps([e.to_dict() for e in self.entries], indent=2, sort_keys=True),
            encoding="utf-8",
        )

    def add(self, entry: Entry) -> Entry:
        self.entries.append(entry)
        self.save()
        return entry

    def touch(self, entry_ids: Iterable[str]) -> None:
        ids = set(entry_ids)
        for e in self.entries:
            if e.id in ids:
                e.uses += 1
        self.save()


def load_base(path: Path = KB_BASE_PATH) -> List[Entry]:
    """Load prior tasks from the JSONL knowledge base."""
    if not path.exists():
        return []
    entries: List[Entry] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except ValueError:
            continue
        raw.setdefault("id", f"base-{lineno}")
        entries.append(Entry.from_dict(raw))
    return entries


# --------------------------------------------------------------------------
# Ranking
# --------------------------------------------------------------------------


def _overlap_score(query_tokens: Sequence[str], entry: Entry) -> float:
    if not query_tokens:
        return 0.0
    entry_tokens = set(_tokenize(entry.query)) | set(_tokenize(" ".join(entry.tags)))
    if not entry_tokens:
        return 0.0
    hits = sum(1 for t in query_tokens if t in entry_tokens)
    coverage = hits / len(set(query_tokens))
    precision = hits / len(entry_tokens)
    return round(0.7 * coverage + 0.3 * precision, 4)


def _bm25(
    query_tokens: Sequence[str],
    docs: Sequence[List[str]],
    index: int,
) -> float:
    if not query_tokens or not docs:
        return 0.0
    n = len(docs)
    avgdl = sum(len(d) for d in docs) / n or 1.0
    doc = docs[index]
    dl = len(doc) or 1
    freq: Dict[str, int] = {}
    for t in doc:
        freq[t] = freq.get(t