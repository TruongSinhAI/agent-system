`kb` -- knowledge-base command group for the agent CLI.

Storage is a single SQLite database (default: ``$KB_STORE`` or
``~/.local/share/agent-kb/kb.sqlite3``) carrying an FTS5 full-text index plus a
hashed vector column, so the knowledge base is portable, inspectable and cheap
to back up.

The module is intentionally usable in two ways:

1. As a CLI command group with four subcommands::

       kb recall "how do I refactor a module" --limit 5 --task-type refactor
       kb add "split the parser before adding the new grammar" --tags parser,refactor
       kb stats
       kb prune --unused-days 30

   * ``kb recall`` ranks stored entries by signature similarity plus recency
     and prints, for each hit, the signature, the score, the recorded tool
     chain and the average duration of the runs that produced it.
   * ``kb add`` stores a new entry from free text, tagging it with ``--tags``
     and computing its signature/embedding immediately.
   * ``kb stats`` prints the entry count, the top 10 most-reused signatures
     (by ``hits``) and the stale entries that have not been hit for 30+ days.
   * ``kb prune`` deletes entries unused for ``--unused-days`` (default 30) and
     reports how many rows and FTS rows were removed.

2. As a library, so the planner can pull context before generating a plan::

       from agent_cli.kb import kb_recall

       for hit in kb_recall("migrate the database schema", task_type="migration", limit=3):
           print(hit.signature, hit.score, hit.tool_chain, hit.avg_duration_ms)

       context = kb_recall("migrate the database schema").as_prompt_context()

The task planner is wired to ``kb recall``: ``planner_prompt()`` prefixes every
task plan with the 3 most similar prior entries (signature, tool chain and avg
duration) as a *proven configuration* block, and records the hits so the reuse
and staleness numbers in ``kb stats`` stay meaningful.

Register the group from the main entrypoint::

    from agent_cli.kb import register_kb
    register_kb(subparsers)          # argparse subparsers / click-like group
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import struct
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Sequence

__all__ = [
    "KBEntry",
    "kb_recall",
    "kb_add",
    "kb_stats",
    "kb_prune",
    "register_kb",
    "planner_prompt",
    "store_path",
    "connect",
]

VEC_DIM = 256
DEFAULT_UNUSED_DAYS = 30
STALE_DAYS = 30
TOP_REUSED = 10
PLANNER_PREFIX_HITS = 3
RECENCY_HALF_LIFE_DAYS = 21.0

_TOKEN_RE = re.compile(r"[a-z0-9]+")


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------

def store_path() -> str:
    """Return the SQLite path used by the knowledge base."""
    env = os.environ.get("KB_STORE")
    if env:
        return os.path.expanduser(env)
    return os.path.join(
        os.environ.get("KB_HOME", os.path.join(os.path.expanduser("~"), ".local", "share")),
        "agent-kb",
        "kb.sqlite3",
    )


_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id              INTEGER PRIMARY KEY,
    signature       TEXT NOT NULL,
    params          TEXT NOT NULL DEFAULT '{}',
    note            TEXT NOT NULL DEFAULT '',
    tags            TEXT NOT NULL DEFAULT '',
    category        TEXT NOT NULL DEFAULT 'general',
    tool_chain      TEXT NOT NULL DEFAULT '',
    avg_duration_ms REAL NOT NULL DEFAULT 0.0,
    confidence      REAL NOT NULL DEFAULT 1.0,
    source          TEXT NOT NULL DEFAULT 'manual',
    sample_count    INTEGER NOT NULL DEFAULT 0,
    hits            INTEGER NOT NULL DEFAULT 0,
    promoted        INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,
    last_hit_at     TEXT
);
CREATE INDEX IF NOT EXISTS entries_category_idx ON entries(category);
CREATE INDEX IF NOT EXISTS entries_last_hit_idx ON entries(last_hit_at);
CREATE