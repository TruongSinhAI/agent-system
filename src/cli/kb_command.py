#!/usr/bin/env python3
"""kb — operator-facing knowledge-base CLI.

Provides the ``kb`` subcommand group with the following verbs:

  kb ingest [--since 7d] [--dry-run]
                                        batch-extract entries from stored
                                        traces via :class:`SuccessIngestor`.
                                        Every successful task recorded inside
                                        the window (``--since``, default
                                        ``7d``) is replayed and distilled into
                                        a knowledge-base entry carrying a
                                        signature, a strategy, a hit count and
                                        a confidence score.  With ``--dry-run``
                                        the derived entries are only reported,
                                        nothing is written to the index.
  kb query "<text>" [--top-k 5]
                                        BM25 (k1=1.5, b=0.75) retrieval over
                                        the entry index, blended with a
                                        recency weight so that recently hit
                                        entries outrank stale ones.  Each hit
                                        prints its signature, strategy,
                                        hit_count and confidence.
  kb promote <id> --to rules
                                        write a live entry into the active
                                        prompt/rules file as a standing
                                        instruction, so the entry is applied on
                                        every subsequent run rather than only
                                        surfaced by ``kb query``.
  kb stats [--json]                     entry count, the top 10 entries by
                                        hit_count and the stale entries whose
                                        ``last_hit_at`` is older than 30 days.

``kb ingest`` is also wired into the nightly cron job, alongside the existing
7-day failure report; see :func:`nightly_cron_lines`.

Every subcommand accepts ``--json`` so the output can be piped into scripts.

Entries live in a single JSON index at ``data/knowledge/index.json`` (override
with ``KB_INDEX_PATH``).  Promoted entries are appended to the active rules
file at ``prompts/rules.md`` (override with ``KB_RULES_FILE``).

The group is registered by :func:`register_kb` and is wired into the shared
argparse entrypoint by :func:`register_all`, alongside the existing
``ingest``, ``rules``, ``trace`` and ``doctor`` command groups.  Click-based
entrypoints wire the same group in via
``src/cli/main.py:register(kb_command)``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

KB_INDEX_PATH = Path(os.environ.get("KB_INDEX_PATH", "data/knowledge/index.json"))
KB_ARCHIVE_DIR = Path(os.environ.get("KB_ARCHIVE_DIR", "kb_archive"))
KB_TRACE_LOG = Path(os.environ.get("KB_TRACE_LOG", "data/traces/log.jsonl"))
KB_RULE_INDEX = Path(os.environ.get("KB_RULE_INDEX", "data/rules/index.json"))
KB_DISTILL_STATE = Path(os.environ.get("KB_DISTILL_STATE", "data/knowledge/distill.json"))
KB_RULES_FILE = Path(os.environ.get("KB_RULES_FILE", "prompts/rules.md"))

_BM25_K1 = 1.5
_BM25_B = 0.75
_EMPTY_INDEX_WARN_AFTER = timedelta(hours=48)
_TOKEN_RE = re.compile(r"[a-z0-9_]+")

DEFAULT_INGEST_WINDOW = "7d"
DEFAULT_TOP_K = 5
STALE_AFTER = timedelta(days=30)
TOP_N_STATS = 10

# The nightly cron line that already carries the 7-day failure report.
_NIGHTLY_FAILURE_REPORT = "0 2 * * *  python3 -m src.cli report failures --window 7d"


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_window(text: str) -> timedelta:
    """Parse a window spec such as ``7d``, ``12h`` or ``30m``."""
    text = (text or "").strip().lower()
    if not text:
        return timedelta(days=7)
    match = re.fullmatch(r"(\d+)([smhdw])", text)
    if not match:
        raise ValueError(f"unparsable window: {text!r}")
    amount, unit = int(match.group(1)), match.group(2)
    return {
        "s": timedelta(seconds=amount),
        "m": timedelta(minutes=amount),
        "h": timedelta(hours=amount),
        "d": timedelta(days=amount),
        "w": timedelta(weeks=amount),
    }[unit]


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _tokenise(text: str) -> List[str]:
    return _TOKEN_RE.findall((text or "").lower())


def _read_index() -> List[Dict[str, Any]]:
    if not KB_INDEX_PATH.exists():
        return []
    try:
        payload = json.loads(KB_INDEX_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(payload, dict):
        payload = payload.get("entries", [])
    return list(payload or [])


def _write_index(entries: Sequence[Dict[str, Any]]) -> None:
    KB_INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    KB_INDEX_PATH.write_text(
        json.dumps({"entries": list(entries)}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _read_traces(since: datetime) -> List[Dict[str, Any]]:
    if not KB_TRACE_LOG.exists():
        return []
    out: List[Dict