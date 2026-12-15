#!/usr/bin/env python3
"""`kb` CLI command group: knowledge-base (KB) lifecycle management.

The knowledge base is the durable memory of the agent fleet: every recurring
success, every retrieved pattern, every confidence score lives here.  This
module exposes the operational interface used to search, grow, measure, and
retire that store, and it is the single source of truth the task planner uses
to ground its prompts in prior experience.

Subcommands
-----------
kb search "<query>" [-k N] [--tags a,b] [--json]
             Ranked retrieval over the store using a BM25 (Okapi) scoring
             function over tokenised ``task_type`` + ``tags`` + ``lesson``
             text.  No network calls, no model downloads.  ``--tags`` filters
             candidates before scoring.  Results are printed with their BM25
             score, id, hit_count, confidence, and always-on flag, ordered
             best-first, and every returned id has its retrieval counters
             bumped unless ``--no-touch`` is passed.
kb add --task-type T --lesson L [--tags a,b] [--confidence 0.5]
             Append a new entry to the store.  A timestamped snapshot is taken
             before the write, and exact-duplicate lessons are rejected unless
             ``--force`` is supplied.
kb stats [--window-days 30] [--top-tags 10] [--json]
             Reports total entry count, throughput (entries/day over the
             trailing window), the top tags by frequency, and the orphaned
             entries -- those with ``hit_count == 0`` that retrieval has never
             surfaced.
kb promote <id> [--unpromote] [--json]
             Mark an entry as always-on policy: it is injected into every
             planning prompt regardless of query similarity, and it is exempt
             from ``kb prune``.
kb prune [--stale-days 90] [--dry-run] [--json]
             Archives entries that were never retrieved (``hit_count == 0``)
             and have not been touched for ``--stale-days`` (default 90) into
             ``knowledge/archive/`` so they drop out of retrieval.

Planner wiring
--------------
``plan_context()`` / ``inject_into_prompt()`` are the integration surface: the
task planner calls them to pull

`kb` CLI command group
----------------------
Four subcommands are exposed on the ``kb`` group:

    kb add <text> [--tags a,b] [--source manual]
    kb search <query> [--top-k 5]
    kb stats
    kb promote <entry_id> --to system-prompt

``kb add`` appends a new entry (id, text, tags, source, timestamps) to the
JSONL store.  ``kb search`` ranks entries by token overlap and prints the
top ``--top-k`` (default 5).  ``kb stats`` reports the entry count, a tag
histogram, the oldest and newest entry, and the average entry length.
``kb promote <entry_id> --to system-prompt`` appends the entry to the
always-on prompt block, which is held to a 2000-character byte budget; when
the budget is exceeded the least-recently-used promoted entries are evicted
until it fits again.

Registration: ``cli.add_command(kb)`` in ``src/cli/main.py``.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List

import click

# --------------------------------------------------------------------------
# Store location and always-on prompt budget
# --------------------------------------------------------------------------

KB_PATH = Path(os.environ.get("KB_PATH", ".agent/kb.jsonl"))
PROMPT_BLOCK_PATH = Path(
    os.environ.get("KB_PROMPT_BLOCK", ".agent/kb_system_prompt.txt")
)

#: Hard byte budget for the always-on (promoted) prompt block.
SYSTEM_PROMPT_BUDGET = 2000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# Store I/O
# --------------------------------------------------------------------------


def _load_entries() -> List[Dict[str, Any]]:
    if not KB_PATH.exists():
        return []
    entries: List[Dict[str, Any]] = []
    with KB_PATH.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return entries


def _write_entries(entries: Iterable[Dict[str, Any]]) -> None:
    KB_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = KB_PATH.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for entry in entries:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")
    tmp.replace(KB_PATH)


def _tokenise(text: str) -> List[str]:
    return [t for t in "".join(c if c.isalnum() else " " for c in text.lower()).split() if t]


# --------------------------------------------------------------------------
# Always-on prompt block (2000-char budget, LRU eviction)
# --------------------------------------------------------------------------


def _load_prompt_block() -> List[Dict[str, Any]]:
    if not PROMPT_BLOCK_PATH.exists():
        return []
    try:
        return json.loads(PROMPT_BLOCK_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []


def _save_prompt_block(block: List[Dict[str, Any]]) -> None:
    PROMPT_BLOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    PROMPT_BLOCK_PATH.write_text(
        json.dumps(block, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _block_size(block: List[Dict[str, Any]]) -> int:
    return sum(len(item["text"]) + 1 for item in block)


def _evict_to_budget(block: List[Dict[str, Any]]) -> List[str]:
    """Drop least-recently-used promoted entries until the block fits."""
    evicted: List[str] = []
    block.sort(key=lambda item: item.get("last_used", 0))
    while block and _block_size(block) > SYSTEM_PROMPT_BUDGET:
        victim = block.pop(0)
        evicted.append(victim["entry_id"])
    return evicted


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


@click.group("kb", help="Knowledge-base (KB) lifecycle management.")
def kb() -> None:
    """Manage the durable agent memory store."""


@kb.command("add", help="Append a new entry to the