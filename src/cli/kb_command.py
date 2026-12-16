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
  kb search <query> [--top-k 10]
                                        keyword + fuzzy match over
                                        ``prompts/patterns.md`` and the stored
                                        episodes, ranked by recurrence count so
                                        the most-repeated pattern wins.
  kb digest [--json]                    prints the top 5 most-reused patterns
                                        and the 3 least-used entries as prune
                                        candidates.
  kb export --format md|json
                                        serialise the whole index (plus the
                                        pattern table) for portability.

The four operator verbs below are the write-side counterpart of the read-side
verbs above and are backed by the BM25 + tag-filter retriever that lives in
:mod:`src.kb.retriever`:

  kb add --task-type X --strategy "..." [--tags a,b] [--dry-run]
                                        append a new entry to the index.  The
                                        entry is seeded with ``times_reused=0``
                                        and ``success_count=0``; tags are
                                        stored as a lower-cased, de-duplicated
                                        list so the retriever can filter on
                                        them exactly.
  kb search --query "..." [--limit 5] [--tags a,b] [--min-reuse N]
                                        retrieve the top-k entries for a free
                                        text query.  Scoring is BM25 over the
                                        query terms plus a reuse-frequency
                                        bonus derived from ``times_reused`` and
                                        ``success_count``; ``--tags`` narrows
                                        the candidate set before scoring and
                                        ``--min-reuse`` drops entries that have
                                        never been applied.
  kb promote <id>
                                        increment ``times_reused`` and
                                        ``success_count`` on the addressed
                                        entry and refresh ``last_reused_at``.
  kb prune --below-reuse 0 --older-than 30d
                                        drop entries whose ``times_reused`` is
                                        below the threshold *and* whose last
                                        reuse is older than the window.

``kb ingest`` is also wired into the nightly cron job, alongside the existing
7-day failure report; see :func:`nightly_cron_lines`.

Every subcommand accepts ``--json`` so the output can be piped into scripts.

Entries live in a single JSON index at ``data/knowledge/index.json`` (override
with ``KB_INDEX_PATH``).  Promoted entries are appended to the active rules
file at ``prompts/rules.md`` (override with ``KB_RULES_FILE``).  ``kb search``
and ``kb digest`` additionally read the pattern table at ``prompts/patterns.md``
(override with ``KB_PATTERNS_FILE``) and the episode store at
``data/episodes`` (override with ``KB_EPISODES_DIR``).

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
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from src.kb.retriever import BM25TagRetriever, RetrievedEntry

KB_INDEX_PATH = Path(os.environ.get("KB_INDEX_PATH", "data/knowledge/index.json"))
KB_ARCHIVE_DIR = Path(os.environ.get("KB_ARCHIVE_DIR", "kb_archive"))
KB_TRACE_LOG = Path(os.environ.get("KB_TRACE_LOG", "data/traces/log.jsonl"))
KB_RULE_INDEX = Path(os.environ.get("KB_RULE_INDEX", "data/rules/index.json"))
KB_DISTILL_STATE = Path(os.environ.get("KB_DISTILL_STATE", "data/knowledge/distill.json"))
KB_RULES_FILE = Path(os.environ.get("KB_RULES_FILE", "prompts/rules.md"))
KB_PATTERNS_FILE = Path(os.environ.get("KB_PATTERNS_FILE", "prompts/patterns.md"))
KB_EPISODES_DIR = Path(os.environ.get("KB_EPISODES_DIR", "data/episodes"))

_BM25_K1 = 1.5
_BM25_B = 0.75
_EMPTY_INDEX_WARN_AFTER = timedelta(hours=48)
_TOKEN_RE = re.compile(r"[a-z0-9_]+")

DEFAULT_INGEST_WINDOW = "7d"
DEFAULT_TOP_K = 5
STALE_AFTER = timedelta(days=30)
TOP_N_STATS = 10
DIGEST_TOP_PATTERNS = 5
DIGEST_PRUNE_CANDIDATES = 3

DEFAULT_SEARCH_LIMIT = 5
DEFAULT_PRUNE_BELOW_REUSE = 0
DEFAULT_PRUNE_OLDER_THAN = "30d"

# The nightly cron line that already carries the 7-day failure report.
_NIGHTLY_FAILURE_REPORT = "0 2 * * *  python3 -m src.cli report failures --window 7d"

# --------------------------------------------------------------------------
# kb list / show / add / prune / digest
# --------------------------------------------------------------------------

#: The entry kinds accepted by ``kb add --kind`` and filtered by ``kb list --kind``.
KB_KINDS = ("lesson", "pattern", "rule", "episode")

_WINDOW_RE = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$", re.IGNORECASE)
_WINDOW_UNITS = {
    "s": "seconds",
    "m": "minutes",
    "h": "hours",
    "d": "days",
    "w": "weeks",
}


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------


def _now() -> datetime