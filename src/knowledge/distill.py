"""Nightly post-task knowledge distillation pipeline.

Entry point (cron):

    python -m src.knowledge.distill --since 24h

For every task completed since the cutoff, this module extracts a reusable
"distillate":

    1. a task signature      -- normalized intent + the tool calls that were used
    2. the winning plan      -- the execution plan that actually succeeded
    3. retries / self-corrections observed while producing that plan
    4. a one-line reusable heuristic

Distillates are deduplicated by cosine similarity (> 0.92 against existing
entries) and *merged* into the existing record rather than appended as a new
one.  The result is written as JSON Lines to ``data/knowledge/entries.jsonl``
with the schema::

    {id, signature, plan, heuristics, source_task_ids,
     use_count, created_at, last_used_at, confidence}

Weekly rule mining
------------------

The same pipeline can run as a weekly job::

    python -m src.knowledge.distill --since 7d

In addition to distilling new entries it clusters the whole knowledge base by
*task fingerprint* (normalized task type + tool-set shape).  Any fingerprint
seen at least ``--min-count`` times (default 20) is promoted to a **rule
candidate**: a proposed one-line heuristic derived from the cluster's
aggregate statistics, e.g.::

    task_type ingest: batch in groups of 50, p95 340ms, skip tool "refetch"
    which added 0 value in 92% of runs

Candidates are appended to ``data/kb/candidates.jsonl`` and a unified diff is
printed against ``rules/proposed.md`` so a human can approve them.  Approved
lines are moved into the active rules file (``rules/active.md``) and removed
from the proposed file.

Flags:
    --dry-run             compute everything, report diffs, write nothing
    --min-confidence 0.6  drop merged entries whose confidence is below threshold
    --weekly              run the fingerprint clustering / rule-candidate pass
    --min-count 20        minimum cluster size before a rule candidate is emitted
    --auto-approve        approve candidates automatically, but only when the
                          rule strictly reduces cost and never changes behavior
                          (requires --min-count >= 100 and --min-confidence 0.95)
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import logging
import math
import os
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "main",
    "Distiller",
    "KnowledgeEntry",
    "EntryStore",
    "RuleCandidate",
    "parse_duration",
    "task_fingerprint",
]

LOG = logging.getLogger("knowledge.distill")

# --------------------------------------------------------------------------- #
# Defaults
# --------------------------------------------------------------------------- #

DEFAULT_ENTRIES_PATH = Path("data/knowledge/entries.jsonl")
DEFAULT_TASKS_PATH = Path("data/tasks/tasks.jsonl")
DEFAULT_CANDIDATES_PATH = Path("data/kb/candidates.jsonl")
DEFAULT_PROPOSED_RULES_PATH = Path("rules/proposed.md")
DEFAULT_ACTIVE_RULES_PATH = Path("rules/active.md")
DEFAULT_SINCE = "24h"
DEFAULT_MIN_CONFIDENCE = 0.6
DEFAULT_SIMILARITY_THRESHOLD = 0.92
DEFAULT_MIN_COUNT = 20

EMBED_DIMS = 512

# Auto-approval is deliberately conservative: a rule may only ever cut cost,
# never alter observed behavior, and it must be backed by a lot of evidence.
AUTO_APPROVE_MIN_COUNT = 100
AUTO_APPROVE_MIN_CONFIDENCE = 0.95

RECORD_FIELDS: Tuple[str, ...] = (
    "id",
    "signature",
    "plan",
    "heuristics",
    "source_task_ids",
    "use_count",
    "created_at",
    "last_used_at",
    "confidence",
)

# Words that carry no signal for fingerprinting.
_STOPWORDS = frozenset(
    """a an the and or but for of to in on at with without by from as is are was
    were be been being do does did done i we you it its my our their this that
    these those please just again then than so such can could should would will
    shall may might must have has had""".split()
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def parse_duration(text: str) -> timedelta:
    """Parse ``24h`` / ``7d`` / ``30m`` / ``90s`` into a timedelta."""
    match = re.fullmatch(r"\s*(\d+)\s*([smhdw])\s*", str(text))
    if not match:
        raise ValueError(f"unparsable duration: {text!r}")
    amount, unit = int(match.group(1)), match.group(2)
    return timedelta(**{"s": "seconds", "m": "minutes", "h": "hours",
                        "d": "days", "w": "weeks"}[unit] * 0 or
                     {unit: amount})  # type: ignore[arg-type]


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", str(text)).lower()
    return re.sub(r"\s+", " ", text).strip()


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * max(0.0, min(1.0, pct))
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return float(ordered[low])
    frac = pos - low
    return float(ordered[low] * (1 - frac) + ordered[high] * frac)


def _stable_id(*parts: str) -> str:
    digest = hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()
    return f"kb-{digest[:16]}"


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in