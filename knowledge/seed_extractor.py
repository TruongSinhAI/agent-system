```python
#!/usr/bin/env python3
"""kb/extractor.py — automatic post-task knowledge extraction.

Runs after every successful task, distils the (prompt, tool-call trace,
final output) triple into a structured knowledge-base entry, and appends it
to the KB store.  Designed to be cheap, idempotent and failure-isolated:
an extractor error must never fail the task that triggered it.

Entry schema (legacy, per-task record)
--------------------------------------
    {
      "id":              str,   # kb-<sha1[:16]> of source task id
      "task_type":       str,   # e.g. code_edit | search | shell | qa | ...
      "intent_keywords": [str], # normalised salient terms from the prompt
      "tool_sequence":   [str], # ordered tool names actually invoked
      "params_used":     {...}, # param key -> observed value kinds (redacted)
      "duration_ms":     int,
      "tokens":          int,
      "outcome":         str,   # success | partial | failure
      "created_at":      str,   # ISO-8601 UTC
      "embedding":       [float] | None
    }

Knowledge schema (distilled, retrieval-facing)
----------------------------------------------
    {
      "id":               str,  # kn-<sha1[:16]> of trigger-hash
      "kind":             str,  # procedure | fact | pitfall
      "trigger":          str,  # normalised trigger phrase (dedupe key)
      "content":          str,  # human/model readable distillation
      "source_trace_id":  str,
      "created_at":       str,  # ISO-8601 UTC
      "hits":             int,
      "last_used":        str | None
    }

Entry points
------------
    kb.on_task_success(task)      # hot path, called by the task runner
    kb.extract_knowledge(trace)   # trace -> list[KnowledgeEntry]
    kb extract --last N           # CLI, manual backfill
    cron: 0 2 * * * kb extract --last 1   # nightly batch

    python seed_extractor.py --date today --dedupe
    cron: 55 23 * * * cd /srv/agent && python seed_extractor.py --date today --dedupe

Backfill note: the KB currently holds 0 entries against ~495 tasks/day of
history, so a 7-day backfill (~3,400 tasks) is required to seed retrieval.
Run it in bounded chunks (`--last 500` x7, or `--since`) so that a single
long-lived process does not hold the whole history in memory.

Seeding note: ~105 task traces land per day.  `seed_extractor.py --date
today --dedupe` parses those traces, upserts by trigger-hash into
`knowledge/entries.jsonl`, and is safe to re-run: the 23:55 cron plus an
immediate bootstrap run leaves the KB non-empty before the next day starts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

KB_DIR = Path(os.environ.get("KB_DIR", "~/.local/share/kb")).expanduser()
KB_PATH = KB_DIR / "entries.jsonl"
KB_INDEX = KB_DIR / "kb.sqlite3"
TASK_HISTORY = Path(os.environ.get("KB_TASK_HISTORY", "~/.local/share/kb/tasks")).expanduser()

EMBED_DIM = int(os.environ.get("KB_EMBED_DIM", "384"))
MAX_KEYWORDS = int(os.environ.get("KB_MAX_KEYWORDS", "12"))
MAX_PARAMS = int(os.environ.get("KB_MAX_PARAMS", "24"))
REDACT_KEYS = {"password", "passwd", "token", "secret", "api_key", "apikey",
               "authorization", "cookie", "credential", "private_key"}
EMBED_BATCH = int(os.environ.get("KB_EMBED_BATCH", "256"))
COMMIT_EVERY = int(os.environ.get("KB_COMMIT_EVERY", "100"))

# --- distilled knowledge store -------------------------------------------

KNOWLEDGE_DIR = Path(os.environ.get("KB_KNOWLEDGE_DIR", "knowledge")).expanduser()
KNOWLEDGE_PATH = KNOWLEDGE_DIR / "entries.jsonl"
TRACES_DIR = Path(os.environ.get("KB_TRACES_DIR",
                                 "~/.local/share/kb/traces")).expanduser()

KINDS = ("procedure", "fact", "pitfall")
EXPECTED_DAILY_TRACES = 105
MAX_CONTENT = int(os.environ.get("KB_MAX_CONTENT", "600"))
MAX_TRIGGERS_PER_TRACE = int(os.environ.get("KB_MAX_TRIGGERS", "24"))

SEED_CRON = "55 23 * * * cd /srv/agent && python seed_extractor.py --date today --dedupe"

STOPWORDS = frozenset("""
a an and are as at be but by for from had has have how i if in into is it its
of on or so that the their then there these they this to was we were what when
where which who will with you your my me us do does did not no yes can could
should would may might must shall am please need want using use used help
""".split())

# --------------------------------------------------------------------------
# schema
# --------------------------------------------------------------------------

SCHEMA_FIELDS: Sequence[str] = (
    "id", "task_type", "intent_keywords", "tool_sequence", "params_used",
    "duration_ms", "tokens", "outcome", "created_at", "embedding",
)

KNOWLEDGE_FIELDS: Sequence[str] = (
    "id", "kind", "trigger", "content", "source