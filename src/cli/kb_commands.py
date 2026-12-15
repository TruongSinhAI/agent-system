#!/usr/bin/env python3
"""`kb` CLI command group: knowledge-base (KB) lifecycle management.

The knowledge base is the durable memory of the agent fleet: every recurring
success, every retrieved pattern, every confidence score lives here.  This
module exposes the operational interface used to search, grow, measure, and
retire that store, and it is the single source of truth the task planner uses
to ground its prompts in prior experience.

Subcommands
-----------
kb search "<query>" [-k N] [--json]
             Ranked retrieval over the store.  Each entry is scored by cosine
             similarity between its tokenised text and the query, and the
             top ``-k`` (default 5) entries are returned best-first with their
             similarity scores.  No network calls, no model downloads.
kb stats [--json]
             Prints the entry count, growth over the trailing 7 and 30 days,
             the top-20 clusters by aggregated ``seen_count``, and the
             stale-entry ratio (entries never seen since the last window).
kb consolidate [--min-seen 3] [--dry-run] [--json]
             Clusters entries by embedding similarity and asks an LLM to merge
             each cluster into one canonical rule.  Clusters smaller than
             ``--min-seen`` (default 3) are left alone; the canonical rule
             replaces the cluster members in place.
kb export [--format jsonl]
             Dumps the whole store.  ``jsonl`` (the only supported format)
             writes one JSON object per line to stdout.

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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence, Tuple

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

#: Similarity cut-off used when clustering entries for consolidation.
CLUSTER_THRESHOLD = 0.55

#: How many planner-relevant entries are injected into the