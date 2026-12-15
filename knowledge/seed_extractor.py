```python
#!/usr/bin/env python3
"""kb/extractor.py — automatic post-task knowledge extraction.

Runs after every successful task, distils the (prompt, tool-call trace,
final output) triple into a structured knowledge-base entry, and appends it
to the KB store.  Designed to be cheap, idempotent and failure-isolated:
an extractor error must never fail the task that triggered it.

Entry schema
------------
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

Entry points
------------
    kb.on_task_success(task)      # hot path, called by the task runner
    kb extract --last N           # CLI, manual backfill
    cron: 0 2 * * * kb extract --last 1   # nightly batch

Backfill note: the KB currently holds 0 entries against ~495 tasks/day of
history, so a 7-day backfill (~3,400 tasks) is required to seed retrieval.
Run it in bounded chunks (`--last 500` x7, or `--since`) so that a single
long-lived process does not hold the whole history in memory.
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


def validate(entry: Dict[str, Any]) -> Dict[str, Any]:
    """Force an entry into the canonical schema (fills gaps, drops extras)."""
    out = {k: entry.get(k) for k in SCHEMA_FIELDS}
    if not out["id"]:
        raise ValueError("entry has no id")
    out["task_type"] = out["task_type"] or "unknown"
    out["intent_keywords"] = list(out["intent_keywords"] or [])
    out["tool_sequence"] = list(out["tool_sequence"] or [])
    out["params_used"] = dict(out["params_used"] or {})
    out["duration_ms"] = int(out["duration_ms"] or 0)
    out["tokens"] = int(out["tokens"] or 0)
    out["outcome"] = out["outcome"] or "unknown"
    out["created_at"] = out["created_at"] or _now()
    out["embedding"] = out["embedding"]
    return out


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# prompt parsing
# --------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_\-]{1,}")


def tokenize(text: str) -> List[str]:
    return [t for t in _TOKEN_RE.findall((text or "").lower()) if t not in STOPWORDS]


def intent_keywords(prompt: str, limit: int = MAX_KEYWORDS) -> List[str]:
    """Salient terms from the prompt: rare-token bias, order preserved."""
    terms = tokenize(prompt)
    if not terms:
        return []
    freq: Dict[str, int] = {}
    for t in terms:
        freq[t] = freq.get(t, 0) + 1
    # Prefer informative tokens: longer, non-numeric, not repeated to death.
    def score(t: str) -> float:
        s = min(len(t), 12) / 12.0
        if t.isdigit():
            s *= 0.25
        s *= 1.0 / (1.0 + 0.35 * (freq[t] - 1))
        return s

    ranked = sorted(set(terms), key=score, reverse=True)[:limit]
    seen = set(terms)
    return [t for t in ranked if t in seen]


# --------------------------------------------------------------------------
# task_type classification
# --------------------------------------------------------------------------

_TOOL_HINTS = {
    "code_edit": {"edit", "