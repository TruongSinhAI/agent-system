#!/usr/bin/env python3
"""kb — operator-facing knowledge-base CLI.

Provides the ``kb`` subcommand group with the following verbs:

  kb add <kind> --trigger "..." --steps-json <file> [--tag T] [--json]
                                        append a hand-written entry of the
                                        given ``kind`` (``procedure``,
                                        ``diagnostic``, ``heuristic``, …).
                                        ``--steps-json`` points at a JSON file
                                        holding the ordered step list (a list,
                                        or an object with a ``steps`` key).
  kb search "<query>" [--top-k 5] [--min-confidence 0.6] [--kind K] [--json]
                                        token-overlap scoring over the entry
                                        text blended with an exact trigger-hash
                                        match; prints the matched steps so an
                                        operator can eyeball quality before the
                                        entry is trusted.
  kb list [--kind procedure] [--sort hits|recent|alpha] [--limit 20] [--json]
                                        tabular dump of live entries with kind,
                                        hit count, confidence and age.
  kb stats [--json]                     entry count, kind distribution, top-10
                                        entries by hits, average hits per entry
                                        and the count of stale entries unused
                                        for more than 30 days.
  kb prune [--older-than 90d] [--min-hits 0] [--dry-run] [--json]
                                        archive low-value entries to
                                        ``kb_archive/`` and drop them from the
                                        live index.
  kb export [--format json|md] [--out PATH]
                                        write the knowledge base as JSON or as
                                        a human-readable ``KNOWLEDGE.md``.

Every subcommand accepts ``--json`` so the output can be piped into scripts.

Entries live in a single JSON index at ``data/knowledge/index.json`` (override
with ``KB_INDEX_PATH``).  Archived entries are written to ``kb_archive/`` as
``kb_archive/<YYYYMMDD>.jsonl`` (one JSON object per line).

``kb search`` is deliberately conservative: an entry only surfaces when either
its trigger hash matches exactly or enough query tokens overlap its text, and
the confidence floor (``--min-confidence``) is applied before the matched steps
are rendered.  The group is registered from the top-level CLI entrypoint
alongside the other command groups by :func:`register`, which attaches
:func:`build_parser`'s ``kb`` subparser to any argparse root (or the equivalent
click group).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

__all__ = [
    "build_parser",
    "register",
    "add_entry",
    "search",
    "list_entries",
    "stats_payload",
    "prune",
    "export",
]

DEFAULT_INDEX_PATH = Path("data/knowledge/index.json")
ARCHIVE_DIR = Path("kb_archive")
KNOWLEDGE_MD_PATH = Path("KNOWLEDGE.md")

TOP_TASK_TYPES = 10
DEFAULT_TOP_LIMIT = 20
DEFAULT_LIST_LIMIT = 20
DEFAULT_PRUNE_AGE = "90d"
DEFAULT_PRUNE_MIN_HITS = 0
DEFAULT_SEARCH_TOP_K = 5
DEFAULT_MIN_CONFIDENCE = 0.6
STALE_DAYS = 30
KINDS = ("procedure", "diagnostic", "heuristic", "snippet", "note")
SORT_KEYS = ("hits", "recent", "alpha")

# hit_count buckets used by ``kb stats``; the last bucket is open-ended.
HIT_BUCKETS = ((0, 0), (1, 1), (2, 4), (5, 9), (10, 24), (25, None))

_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "but", "by", "for", "if",
        "in", "is", "it", "of", "on", "or", "the", "to", "with", "when",
    }
)


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _index_path() -> Path:
    return Path(os.environ.get("KB_INDEX_PATH", DEFAULT_INDEX_PATH))


def _parse_since(spec: str) -> datetime:
    """Parse a relative age spec such as ``90d``, ``12h`` or ``4w``."""
    spec = (spec or "").strip().lower()
    if not spec:
        return _now()
    match = re.fullmatch(r"(\d+)\s*([smhdw])", spec)
    if not match:
        raise ValueError(f"unrecognised age spec: {spec!r}")
    amount = int(match.group(1))
    unit = match.group(2)
    delta = {
        "s": timedelta(seconds=amount),
        "m": timedelta(minutes=amount),
        "h": timedelta(hours=amount),
        "d": timedelta(days=amount),
        "w": timedelta(weeks=amount),
    }[unit]
    return _now() - delta


def _tokenize(text: str) -> List[str]:
    return [t for t in _TOKEN_RE.findall((text or "").lower()) if t not in _STOPWORDS]


def _trigger_hash(trigger: str) -> str:
    """Stable, order-insensitive hash of a trigger phrase."""
    joined = " ".join(sorted(_tokenize(trigger)))
    return hashlib.sha1(joined.encode("utf-8")).hexdigest()[:16]


def _entry_text(entry: Mapping[str, Any]) -> str:
    parts = [str(entry.get("trigger", "")), str(entry.get("kind", ""))]
    for step in entry.get("steps", []) or []:
        if isinstance(step, Mapping):
            parts.append(str(step.get("text", "")))
            parts.append(str(step.get("tool", "")))
        else:
            parts.append(str(step))
    return " ".join(parts)


def _entry_hits(entry: Mapping[str, Any]) -> int:
    try:
        return int(entry.get("hit_count", entry.get("hits", 0)) or 0)
    except (TypeError, ValueError):
        return 0


def _entry_confidence(entry: Mapping[str, Any]) -> float:
    try:
        return float(entry.get("confidence", 1.0))
    except (TypeError, ValueError):
        return 1.0


def _entry_dt(entry: Mapping[str, Any], key: str) -> Optional[datetime]:
    raw = entry.get(key)
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw