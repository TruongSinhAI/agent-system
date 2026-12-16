#!/usr/bin/env python3
"""kb — operator-facing knowledge-base CLI.

Provides the ``kb`` subcommand group with the following verbs:

  kb add <kind> <key> <value> [--tag T] [--steps-json <file>] [--json]
                                        append a hand-written entry of the
                                        given ``kind`` (``procedure``,
                                        ``diagnostic``, ``heuristic``, …).
                                        ``<key>`` is the trigger key an
                                        operator would type and ``<value>`` is
                                        the body of the entry.  ``--steps-json``
                                        points at a JSON file holding the
                                        ordered step list (a list, or an object
                                        with a ``steps`` key).
  kb ingest [--since 7d] [--dry-run] [--json]
                                        backfill the KB from historical task
                                        logs: replay every task recorded in the
                                        window (``--since``, default ``7d``) and
                                        emit the procedures, diagnostics and
                                        heuristics implied by each one.  With
                                        ``--dry-run`` the derived entries are
                                        only reported, nothing is written to the
                                        index.
  kb search "<query>" [--k 5] [--top-k 5] [--min-confidence 0.6] [--kind K] [--json]
                                        token-overlap scoring over the entry
                                        text blended with an exact trigger-hash
                                        match; ``--top-k`` (alias ``--k``)
                                        caps the number of hits returned,
                                        default 5.  Prints the matched steps so
                                        an operator can eyeball quality before
                                        the entry is trusted.
  kb top [--by hits|score] [--limit 20] [--json]
                                        highest-value live entries; always
                                        prints a one-line summary (total
                                        entries, top 3 by hits).
  kb list [--kind procedure] [--sort hits|recent|alpha] [--limit 20] [--json]
                                        tabular dump of live entries with kind,
                                        hit count, confidence and age.
  kb stats [--json]                     entry count, kind distribution,
                                        coverage by ``task_type`` (how many
                                        entries serve each task type), oldest
                                        and newest entry, duplicate rate
                                        (near-identical entries as a share of
                                        the index), top-10 entries by hits,
                                        average hits per entry and the count of
                                        stale entries unused for more than
                                        30 days.
  kb prune [--stale-days 30] [--older-than 90d] [--min-hits 1] [--dry-run] [--json]
                                        archive low-value entries to
                                        ``kb_archive/`` and drop them from the
                                        live index.  ``--stale-days`` (default
                                        30) archives entries with zero
                                        retrievals for that many days.
                                        ``--older-than`` (default ``90d``)
                                        additionally archives every entry whose
                                        last retrieval is older than that
                                        window, regardless of hit count.
  kb export [--format json|md|markdown] [--out PATH]
                                        write the knowledge base as JSON or as
                                        a human-readable ``KNOWLEDGE.md``.
                                        ``markdown`` is accepted as an alias of
                                        ``md``.
  kb status [--json]
                                        one-shot health report: live entry
                                        count (and per-kind breakdown), when the
                                        last distill run happened, the size of
                                        the trace log (bytes and line count) and
                                        the top 5 task types by recorded volume.
  kb search-bm25 "<query>" [--k 5] [--json]
                                        BM25 (k1=1.5, b=0.75) retrieval over the
                                        union of distilled rules and raw trace
                                        records; each hit reports its source
                                        (``rule`` or ``trace``) and score.
  kb promote <trace_id> --to rule [--json]
                                        manually promote a recorded trace into a
                                        first-class rule: the trace's steps and
                                        outcome are lifted into a rule entry in
                                        the live index, tagged ``promoted`` and
                                        linked back to ``trace_id``.  Idempotent
                                        — promoting the same trace twice returns
                                        the existing rule.

Every subcommand accepts ``--json`` so the output can be piped into scripts.

Entries live in a single JSON index at ``data/knowledge/index.json`` (override
with ``KB_INDEX_PATH``).  Archived entries are written to ``kb_archive/`` as
``kb_archive/<timestamp>-<kind>-<key>.json``.

The group is registered by :func:`register_kb` and is wired into the shared
argparse entrypoint by :func:`register_all`, alongside the existing
``ingest``, ``rules``, ``trace`` and ``doctor`` command groups.
"""

from __future__ import annotations

import argparse
import json
import os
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

_BM25_K1 = 1.5
_BM25_B = 0.75


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_age(value: str) -> timedelta:
    """Parse a duration such as ``7d``, ``90d``, ``12h`` or ``30m``."""
    value = str(value).strip().lower()
    if not value:
       