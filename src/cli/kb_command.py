#!/usr/bin/env python3
"""kb — operator-facing knowledge-base CLI.

Provides the ``kb`` subcommand group with four actions:

  kb ingest <path> [--kind K] [--tag a,b] [--source-task-id ID]
         [--dry-run] [--json]
                                        bulk-import markdown or JSON logs into the
                                        knowledge base.  Markdown is split on
                                        ``#``/``##`` headings into episodes; JSON
                                        accepts a list of records or a JSONL
                                        stream.  Near-identical episodes are
                                        merged instead of duplicated.
  kb search <query> [--top-k 5] [--tag X] [--kind K] [--since 7d] [--json]
                                        semantic + tag-filtered retrieval.
                                        Ranks by embedding cosine similarity
                                        fused with a SQLite FTS5 BM25 pass, and
                                        prints ``id / score / snippet`` per hit.
  kb stats [--json]                     entries by kind, by tag, by age bucket,
                                        plus the top-10 most-reused episodes.
  kb prune [--older-than 90d] [--min-score 0.1] [--dry-run] [--json]
                                        archive low-reuse entries older than the
                                        window into ``data/knowledge/archive.json``
                                        and drop them from the live index.

Every subcommand accepts ``--json`` so the output can be piped into scripts.

Entries live in a single JSON index at ``data/knowledge/index.json`` (override
with ``KB_INDEX_PATH``).  Alongside it a SQLite FTS5 index is maintained at
``data/knowledge/fts.db`` (override with ``KB_FTS_PATH``) so that ``kb search``
can combine dense embedding similarity with lexical BM25 matching, and
``kb list``/``kb prune`` can filter without loading the whole index.

Register the group from ``src/cli/main.py`` with::

    from src.cli.kb import register as register_kb
    register_kb(subparsers)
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
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# paths
# --------------------------------------------------------------------------- #

_KB_ROOT = Path(os.environ.get("KB_ROOT", "data/knowledge"))
DEFAULT_INDEX_PATH = Path(os.environ.get("KB_INDEX_PATH", _KB_ROOT / "index.json"))
DEFAULT_FTS_PATH = Path(os.environ.get("KB_FTS_PATH", _KB_ROOT / "fts.db"))
DEFAULT_ARCHIVE_PATH = _KB_ROOT / "archive.json"

_EMBED_DIM = 256
_SNIPPET_CHARS = 160
_AGE_BUCKETS = (("0-7d", 0, 7), ("8-30d", 7, 30), ("31-90d", 30, 90), ("90d+", 90, None))


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_duration(text: str) -> timedelta:
    """Parse ``90d`` / ``12h`` / ``30m`` / ``4w`` into a timedelta."""
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*", str(text), re.I)
    if not match:
        raise argparse.ArgumentTypeError(
            f"invalid duration {text!r}; use e.g. 90d, 12h, 30m, 4w"
        )
    amount, unit = float(match.group(1)), match.group(2).lower()
    factor = {"s": 1, "m": 6