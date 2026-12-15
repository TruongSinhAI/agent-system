#!/usr/bin/env python3
"""kb — operator-facing knowledge-base CLI.

Provides the ``kb`` subcommand group with the following verbs:

  kb list [--type T] [--sort seen_count] [--limit 20] [--json]
                                        tabular dump of the top entries with
                                        seen count, average latency and
                                        last-used timestamp.
  kb show <id> [--json]                 full trace plus recorded tool calls for
                                        a single entry (or ``cand-…`` candidate).
  kb promote <id> --to playbooks/<name>.md [--json]
                                        write a distilled playbook from a
                                        high-count entry, running an LLM
                                        summarization pass when one is
                                        available.
  kb prune [--older-than 90d] [--min-hits 1] [--dry-run] [--json]
                                        archive low-value entries to
                                        ``kb_archive/`` and drop them from the
                                        live index.
  kb stats [--json]                     entry count, hit_count distribution,
                                        stale entries (>30d unused) and growth
                                        rate.
  kb top [--limit 20] [--json]          most-reused patterns, highest hit count
                                        first.
  kb add --key <sig> --pattern <text> [--tag T] [--kind K] [--json]
                                        append a hand-written pattern to the
                                        live index.
  kb export [--format json|md] [--out PATH]
                                        write the knowledge base as JSON or as
                                        a human-readable ``KNOWLEDGE.md``.
  kb search <query> [--limit 5] [--tag T] [--kind K] [--task-type T]
                    [--no-embed] [--json]
                                        BM25 over entry text, optionally
                                        blended with an embedding score
                                        (reciprocal-rank fusion); returns the
                                        top N with signature, reuse_count and
                                        last_used.  ``--task-type ""`` plus an
                                        empty query yields the top-3 entries
                                        applicable to the current task type.
  kb distill [--since 7d] [--min-occurrences 5] [--json]
                                        run the distiller on demand: cluster
                                        recent entries by signature and emit
                                        merge candidates for signatures seen at
                                        least ``--min-occurrences`` times.
  kb retire <entry_id> [--json]         manually retire an entry: archive it
                                        with ``status=retired`` and drop it
                                        from the live index.
  kb status [--json]                    operator health snapshot: entry count,
                                        top 10 task types by frequency and
                                        average latency per task type.
  kb seed [--since 7d] [--json]         batch-ingest the last ``--since`` of
                                        task logs into ``knowledge/base.jsonl``
                                        by running :func:`distill` over them.

Every subcommand accepts ``--json`` so the output can be piped into scripts.

Entries live in a single JSON index at ``data/knowledge/index.json`` (override
with ``KB_INDEX_PATH``).  Archived entries are written to ``kb_archive/`` as
``kb_archive/<YYYYMMDD>.jsonl`` (one JSON object per line).  Seeded patterns
are appended, one JSON object per line, to ``knowledge/base.jsonl``.

``kb stats`` is also the single source of truth for the reuse curve: the daily
summary imports :func:`stats_payload` / :func:`daily_summary_lines` so the
operator sees reuse, not just task count.

The group is registered from the top-level CLI entrypoint alongside the other
command groups by :func:`register`, which attaches :func:`build_parser`'s
``kb`` subparser to any argparse root (or the equivalent click group).
"""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

__all__ = [
    "build_parser",
    "register",
    "status_payload",
    "stats_payload",
    "top_patterns",
    "add_entry",
    "seed",
    "export",
    "distill",
    "daily_summary_lines",
    "list_entries",
    "show_entry",
    "promote_entry",
    "prune",
]

DEFAULT_INDEX_PATH = Path("data/knowledge/index.json")
ARCHIVE_DIR = Path("kb_archive")
KNOWLEDGE_BASE_PATH = Path("knowledge/base.jsonl")
KNOWLEDGE_MD_PATH = Path("KNOWLEDGE.md")
TASK_LOG_PATH = Path("data/logs/tasks.jsonl")
PLAYBOOK_DIR = Path("playbooks")

TOP_TASK_TYPES = 10
DEFAULT_TOP_LIMIT = 20
DEFAULT_SINCE = "7d"
DEFAULT_LIST_LIMIT = 20
DEFAULT_PRUNE_AGE = "90d"
DEFAULT_PRUNE_MIN_HITS = 1
STALE_DAYS = 30

# hit_count buckets used by ``kb stats``; the last bucket is open-ended.
HIT_BUCKETS = ((0, 0), (1, 1), (2, 4), (5, 9), (10, 24), (25, None))


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _index_path() -> Path:
    return Path(os.environ.get("KB_INDEX_PATH", DEFAULT_INDEX_PATH))


def _parse_since(spec: str) -> datetime:
    """Parse a relative duration such as ``7d``, ``12h`` or ``30m``."""
    spec = (spec or "").strip().lower()
    if not spec:
        return datetime.min.replace(tzinfo=timezone.utc)
    unit = spec[-1]
    try:
        amount = int(spec[:-1])
    except ValueError:
        raise SystemExit(f"invalid --since value: {spec!r} (expected e.g. 7d)")
    delta = {
        "d": timedelta(days=amount),
        "h": timedelta(hours=amount),
        "m": timedelta(minutes=amount),
        "w": timedelta(weeks=amount),
    }.get(unit)
    if delta is None:
        raise SystemExit(f"invalid --since unit in {spec!r} (use d/h/m/w)")
    return _now() - delta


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


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf