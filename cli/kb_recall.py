"""
kb — knowledge-base CLI and prompt-assembler retrieval hook.

Provides:

  * ``kb recall <query> [--k 5] [--min-score 0.7]``
        Rank knowledge entries against a query and emit them as JSON.

  * ``kb stats``
        Print entry count, the top-10 most-reused entries, and the hit-rate
        of the prompt-assembler retrieval hook.

  * ``retrieval_hook(prompt, query)``
        Called by ``prompts/assembler.py`` before each task; injects a
        ``## Prior successful approaches`` block when the best match meets
        the minimum score.
"""

from __future__ import annotations

import argparse
import json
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

DEFAULT_K = 5
DEFAULT_MIN_SCORE = 0.7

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


def rank(
    store: KBStore,
    query: str,
    k: int = DEFAULT_K,
    min_score: float = DEFAULT_MIN_SCORE,
) -> List[Tuple[Entry, float]]:
    q_tokens = _tokenize(query)
    scored = [(e, _overlap_score(q_tokens, e)) for e in store.entries]
    scored = [(e, s) for e, s in scored if s >= min_score]
    scored.sort(key=lambda pair: (-pair[1], pair[0].uses, pair[0].created))
    return scored[: max(0, k)]


# --------------------------------------------------------------------------
# Retrieval hook (used by prompts/assembler.py)
# --------------------------------------------------------------------------


def _load_hook_stats() -> Dict[str, int]:
    if HOOK_STATS_PATH.exists():
        try:
            return json.loads(HOOK_STATS_PATH.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            pass
    return {"calls": 0, "hits": 0}


def _save_hook_stats(stats: Dict[str, int]) -> None:
    HOOK_STATS_PATH.parent.mkdir(parents=True, exist_ok=True)
    HOOK_STATS_PATH.write_text(json.dumps(stats, indent=2, sort_keys=True), encoding="utf-8")


def retrieval_hook(
    prompt: str,
    query: str,
    k: int = DEFAULT_K,
    min_score: float = DEFAULT_MIN_SCORE,
    store: Optional[KBStore] = None,
) -> str:
    """Inject a ``## Prior successful approaches`` block when min-score is met."""
    store = store or KBStore().load()
    stats = _load_hook_stats()
    stats["calls"] += 1

    matches = rank(store, query, k=k, min_score=min_score)
    if not matches:
        _save_hook_stats(stats)
        return prompt

    stats["hits"] += 1
    _save_hook_stats(stats)
    store.touch([e.id for e, _ in matches])

    lines = ["## Prior successful approaches", ""]
    for entry, score in matches:
        lines.append(f"- [{score:.2f}] {entry.approach.strip()}")
        if entry.outcome:
            lines.append(f"  - outcome: {entry.outcome.strip()}")
    lines.append("")

    block = "\n".join(lines)
    if "## Prior successful approaches" in prompt:
        return re.sub(
            r"## Prior successful approaches\n.*?(?=\n## |\Z)",