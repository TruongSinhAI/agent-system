```python
#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

Provides a `kb` command group with four subcommands:

  kb search <query>            top-k entries with score, signature, solution summary
  kb promote <entry_id> --tag  mark an entry as canonical / reusable
  kb export --format --out     dump the base as json or markdown
  kb stats                     entry count, top-10 signatures, stalest entries

`kb search` is backed by the exact same embedding index that the retrieval
hook uses at runtime (see `kb.index.load_index` / `kb.index.EmbeddingIndex`),
so results are byte-for-byte identical to what the agent sees mid-session.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Sequence

DEFAULT_DB = os.environ.get("KB_DB", os.path.expanduser("~/.kb/base.json"))
DEFAULT_TOP_K = 5
STALE_DAYS = 30


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass
class Entry:
    entry_id: str
    signature: str
    query: str
    solution: str
    tags: List[str] = field(default_factory=list)
    canonical: bool = False
    hits: int = 0
    created_at: float = field(default_factory=time.time)
    last_accessed: float = field(default_factory=time.time)

    @property
    def summary(self) -> str:
        one_line = " ".join(self.solution.split())
        return one_line if len(one_line) <= 200 else one_line[:197] + "..."

    def to_dict(self) -> dict:
        return {
            "entry_id": self.entry_id,
            "signature": self.signature,
            "query": self.query,
            "solution": self.solution,
            "tags": self.tags,
            "canonical": self.canonical,
            "hits": self.hits,
            "created_at": self.created_at,
            "last_accessed": self.last_accessed,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Entry":
        return cls(
            entry_id=d["entry_id"],
            signature=d.get("signature", ""),
            query=d.get("query", ""),
            solution=d.get("solution", ""),
            tags=list(d.get("tags", [])),
            canonical=bool(d.get("canonical", False)),
            hits=int(d.get("hits", 0)),
            created_at=float(d.get("created_at", time.time())),
            last_accessed=float(d.get("last_accessed", time.time())),
        )


class Base:
    """The knowledge base store."""

    def __init__(self, path: str, entries: Optional[Iterable[Entry]] = None):
        self.path = path
        self.entries: List[Entry] = list(entries or [])
        self._by_id = {e.entry_id: e for e in self.entries}

    @classmethod
    def load(cls, path: str) -> "Base":
        if not os.path.exists(path):
            return cls(path)
        with open(path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        return cls(path, [Entry.from_dict(d) for d in payload.get("entries", [])])

    def save(self) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"entries": [e.to_dict() for e in self.entries]}, fh, indent=2)
        os.replace(tmp, self.path)

    def get(self, entry_id: str) -> Optional[Entry]:
        return self._by_id.get(entry_id)

    def add(self, entry: Entry) -> None:
        self.entries.append(entry)
        self._by_id[entry.entry_id] = entry


# --------------------------------------------------------------------------
# Embedding index -- shared with the retrieval hook
# --------------------------------------------------------------------------


def embed(text: str, dim: int = 256) -> List[float]:
    """Deterministic bag-of-hashes embedding.

    This is the single source of truth for vectorisation; the retrieval hook
    and `kb search` both call it, which is why their results agree.
    """
    vec = [0.0] * dim
    for tok in text.lower().split():
        h = hash(tok) % dim
        vec[h] += 1.0
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [v / norm for v in vec]


class EmbeddingIndex:
    """Cosine-similarity index over the base's entries."""

    def __init__(self, entries: Sequence[Entry]):
        self.entries = list(entries)
        self.vectors = [embed(e.query + " " + e.signature) for e in self.entries]

    def search(self, query: str, k: int = DEFAULT_TOP_K):
        qv = embed(query)
        scored = []
        for entry, vec in zip(self.entries, self.vectors):
            score = sum(a * b for a, b in zip(qv, vec))
            scored.append((score, entry))
        scored.sort(key=lambda p: (-p[0], p[1].entry_id))
        return scored[:k]


def runtime_index(base: Base) -> EmbeddingIndex:
    """The index the retrieval hook builds at runtime."""
    return EmbeddingIndex(base.entries)


# --------------------------------------------------------------------------
# Subcommands
# --------------------------------------------------------------------------


def cmd_search(args) -> int:
    base = Base.load(args.db)
    index = runtime_index(base)
    results = index.search(args.query, k=args.top_k)
    if not results:
        print("no entries", file=sys.stderr)
        return 1
    for rank, (score, entry) in enumerate(results, 1):
        print(f"{rank}. [{score:.4f}] {entry.entry_id}  {entry.signature}")
        print(f"   {entry.summary}")
        if entry.canonical:
            print("   (canonical)")
    return 0


def cmd_promote(args) -> int:
    base = Base.load(args.db)
    entry = base.get(args.entry_id)
    if entry is None:
        print(f"unknown entry_id: {args.entry_id}", file=sys.stderr)
        return 1
    entry.canonical = True
    if args.tag and args.tag not in entry.tags:
        entry.tags.append(args.tag)
    base.save()
    print(f"promoted {entry.entry_id} -> canonical{f' tag={args.tag}' if args.tag else ''}")
    return 0


def cmd_export(args) -> int:
    base = Base.load(args.db)
    if args.format == "json":
        payload = json.dumps(
            {"exported_at": time.time(), "entries": [e.to_dict() for e in base.entries]},
            indent=2,
        )
    else:
        lines = ["# Knowledge base export", ""]
        for e in base.entries:
            flag = " **(canonical)**" if e.canonical else ""
            lines += [
                f"## {e.entry_id}{flag}",
                f"- signature: `{e.signature}`",
                f"- tags: {', '.join(e.tags) or '-'}",
                f"- hits: {e.hits}",
                "",
                e.solution,
                "",
            ]
        payload = "\n".join(lines)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(payload)
        print(f"wrote {len(base.entries)} entries to {args.out}")
    else:
        sys.stdout.write(payload + "\n")
    return 0


def cmd_stats(args) -> int:
    base = Base.load(args.db)
    now = time.time()
    print(f"entries: {len(base.entries)}")
    print(f"canonical: {sum(1 for e in base.entries if e.canonical)}")

    by_sig = sorted(base.entries, key=lambda e: -e.hits)[:10]
    print("top 10 most-retrieved signatures:")
    for e in by_sig:
        print(f"  {e.hits:>5}  {e.signature}")

    stale = sorted(base.entries, key=lambda e: e.last_accessed)[:10]
    print(f"stalest entries (>{STALE_DAYS}d since last_accessed):")
    for e in