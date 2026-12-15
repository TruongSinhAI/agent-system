#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base over the entry tree in
`knowledge/entries/`, one JSON file per entry, read by the planner before
every run and written by the extraction pipeline as well as by hand. Every
subcommand reads and writes that same tree and prints its result as a
compact table, except `kb query --json` and `kb export --format json`, which
emit JSON so an agent can call them programmatically. The group is registered
in `src/cli/main.py` as a top-level subcommand alongside the existing command
groups and is reachable from it as `python -m src.cli kb ...`; every
subcommand prints its result as a table when stdout is a TTY and as JSON
otherwise, so the same invocation is readable by an operator at a terminal
and parseable by a caller piping the CLI into a tool.

Command groups
--------------
python -m src.cli kb add <type> --signature <sig> --body <text>
    Write one entry by hand for manual curation, bypassing the extraction
    pipeline. `<type>` names the task type the entry belongs to,
    `--signature <sig>` pins the prompt signature the rule was distilled
    from, and `--body <text>` is stored verbatim as the entry body with no
    truncation. `--tag T` may be repeated to attach any number of tags, and
    `--confidence 0-1` pins the entry's confidence explicitly instead of
    inheriting the value the extractor computed. An entry written this way
    enters the store as `candidate` with a zero hit count until retrieval
    cites it, so manually curated context is held to the same promotion path
    as extracted context rather than being trusted on arrival.

    python -m src.cli kb add retry --signature "retry.*failed_step" \
        --body "Re-run the failed step before opening a new task; the retry
        counter is per-step, not per-task." --tag retry --tag rollback \
        --confidence 0.9

python -m src.cli kb query <text> [--top-k 5] [--json]
    Rank the store against a query and return the top-k entries, each with
    its score and its verification status. Ranking is hybrid: a BM25 pass
    over the indexed fields

kb -- knowledge-base CLI (add / search / prune / digest)
--------------------------------------------------------
The `kb` group exposes four subcommands used both by operators and by the
agent runtime:

    python -m src.cli kb add <text> --tags a,b --source <task_id>
        Append one entry to the store. `<text>` is the rule body, `--tags`
        takes a comma-separated tag list, and `--source <task_id>` records
        the task the entry was distilled from so provenance survives
        promotion. Entries added this way start as `candidate`.

    python -m src.cli kb search <query> --top-k 5
        Return the top-k entries matching `<query>`, highest score first.
        This is the read path the agent's pre-task hook calls.

    python -m src.cli kb prune --older-than 90d --dry-run
        Drop entries older than the given age. `--dry-run` prints the
        entries that would be removed and writes nothing; without it the
        removal is applied.

    python -m src.cli kb digest --since 7d
        Cluster the entries created in the given window and print the top
        10 recurring patterns as candidate rules, ready to be promoted.

Wiring: `kb search` is called from the agent's pre-task hook, which injects
the top-3 matching entries into the system prompt before the planner runs.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, List, Optional, Sequence

ENTRY_DIR = Path("knowledge/entries")
TOP_K_DEFAULT = 5
DIGEST_TOP = 10
PRE_TASK_INJECT = 3


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------
@dataclass
class Entry:
    id: str
    text: str
    tags: List[str] = field(default_factory=list)
    source: Optional[str] = None
    status: str = "candidate"
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_json(self) -> dict:
        return {
            "id": self.id,
            "text": self.text,
            "tags": self.tags,
            "source": self.source,
            "status": self.status,
            "created_at": self.created_at,
        }

    @classmethod
    def from_json(cls, raw: dict) -> "Entry":
        return cls(
            id=raw["id"],
            text=raw["text"],
            tags=list(raw.get("tags", [])),
            source=raw.get("source"),
            status=raw.get("status", "candidate"),
            created_at=raw.get("created_at", ""),
        )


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


# --------------------------------------------------------------------------
# ranking
# --------------------------------------------------------------------------
_TOKEN = re.compile(r"[a-z0-9_]+")


def _tokens(text: str) -> List[str]:
    return _TOKEN.findall(text.lower())


def score(query: str, entry: Entry) -> float:
    q = set(_tokens(query))
    if not q:
        return 0.0
    body = set(_tokens(entry.text))
    tags = set(_tokens(" ".join(entry.tags)))
    overlap = len(q & body) + 2.0 * len(q & tags)
    return overlap / len(q)


def search(
    query: str, top_k: int = TOP_K_DEFAULT, entry_dir: Path = ENTRY_DIR
) -> List[Entry]:
    ranked = sorted(load_entries(entry_dir), key=lambda e: score(query, e), reverse=True)
    return [e for e in ranked[:top_k] if score(query, e) > 0]


# --------------------------------------------------------------------------
# subcommands
# --------------------------------------------------------------------------
def cmd_add(args: argparse.Namespace) -> int:
    tags = [t.strip() for t in args.tags.split(",") if t.strip()]
    entry = Entry(
        id=f"{datetime.now(timezone.utc).strftime('%Y