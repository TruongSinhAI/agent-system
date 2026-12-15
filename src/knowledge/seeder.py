"""Automatic knowledge seeding from the task execution log.

This module turns the raw task execution log into durable, reusable knowledge.

Pipeline
--------
1. Scan the task execution log (JSONL or JSON array) record by record.
2. Extract ``(task_signature, approach, outcome, duration, tool_calls)`` tuples.
3. Cluster the tuples by task type.
4. Rank the successful patterns by frequency and confidence.
5. Write the top-N highest-frequency successful patterns into
   ``knowledge/patterns/*.md`` with YAML frontmatter::

       ---
       source: 'auto-seeded'
       task_type: <type>
       occurrences: <int>
       success_rate: <float>
       last_updated: <ISO-8601 timestamp>
       ---

Wiring
------
* Post-batch hook: :func:`run_post_batch_hook` (registered via
  :func:`register_post_batch_hooks`) fires automatically after every
  ``SEED_BATCH_SIZE`` (50) completed tasks.
* CLI: ``system kb seed --dry-run`` is served by :func:`build_parser` /
  :func:`seed_command`, which the ``system`` entrypoint mounts under the
  ``kb`` subcommand group.

Only entries previously written by this seeder (``source: 'auto-seeded'``) are
overwritten; hand-authored pattern files are never touched.

Cold start
----------
An empty knowledge base is bootstrapped by :class:`ColdStartSeeder`, which runs
once (guarded by ``knowledge/.cold-start``) and ingests three sources:

* the repo's README/docs, split into ~200-token chunks;
* the last 30 days of git commit messages;
* the hand-authored ``knowledge/seed/operating_constraints.md`` hard rules.

Every cold-start entry carries ``provenance`` and ``expires_at`` frontmatter;
:func:`demote_stale_seeds` moves entries whose ``expires_at`` has passed (90
days by default) into ``knowledge/patterns/demoted/``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_LOG_PATH = Path("logs") / "tasks.jsonl"
KNOWLEDGE_DIR = Path("knowledge") / "patterns"
FRONTMATTER_SOURCE = "auto-seeded"

#: A seeding pass runs automatically after every N completed tasks.
SEED_BATCH_SIZE = 50
DEFAULT_MIN_CONFIDENCE = 0.7
DEFAULT_TOP_N = 25
MIN_OCCURRENCES = 3

SUCCESS_OUTCOMES = {"success", "succeeded", "completed", "ok", "pass", "passed", "resolved"}
FAILURE_OUTCOMES = {"failure", "failed", "error", "timeout", "cancelled", "canceled", "aborted"}
COMPLETED_OUTCOMES = SUCCESS_OUTCOMES | {"done", "finished", "closed"}

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.DOTALL)
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_WS_RE = re.compile(r"\s+")

# --------------------------------------------------------------------------- #
# Cold-start configuration
# --------------------------------------------------------------------------- #

#: Documents scanned on the very first seeding run.
COLD_START_DOC_GLOBS = ("README.md", "README.rst", "README", "docs/**/*.md", "docs/**/*.rst")
#: Each documentation chunk is sized to roughly this many tokens.
CHUNK_TOKEN_BUDGET = 200
#: Rough characters-per-token estimate; avoids pulling in a tokenizer.
_CHARS_PER_TOKEN = 4
#: Only this many days of git history are ingested.
GIT_LOG_DAYS = 30
#: Cold-start seeds are demoted once this many days have elapsed.
SEED_STALE_DAYS = 90
#: Hand-authored hard rules (rate limits, forbidden APIs, retry budgets, ...).
OPERATING_CONSTRAINTS_PATH = Path("knowledge") / "seed" / "operating_constraints.md"
#: Marker written once the cold start has completed.
COLD_START_MARKER = Path("knowledge") / ".cold-start"
DEMOTE_DIR = KNOWLEDGE_DIR / "demoted"

PROVENANCE_DOCS = "repo-docs"
PROVENANCE_GIT = "git-log"
PROVENANCE_CONSTRAINTS = "operating-constraints"


def _utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class TaskRecord:
    """A single ``(task_signature, approach, outcome, duration, tool_calls)`` tuple."""

    task_signature: str
    approach: str
    outcome: str
    duration: float | None
    tool_calls: Tuple[str, ...]
    task_type: str
    confidence: float
    raw: Mapping[str, Any] = field(default_factory=dict, compare=False, hash=False)

    @property
    def succeeded(self) -> bool:
        return self.outcome.strip().lower() in SUCCESS_OUTCOMES

    @property
    def failed(self) -> bool:
        return self.outcome.strip().lower() in FAILURE_OUTCOMES


@dataclass
class PatternCandidate:
    """A clustered