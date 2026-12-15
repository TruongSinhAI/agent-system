`learn` CLI -- mine the knowledge base for recurring playbooks and report health.

Commands
--------
learn mine  [--since 7d] [--min-count 3] [--top 20] [--inject]
    Clusters knowledge entries by ``task_type`` and then by prompt-embedding
    similarity, and emits ranked "playbooks": recurring task signatures that
    carry their most frequent winning plan/tool sequence, median duration and
    success count.  Markdown is written to ``reports/playbooks/<date>.md`` (plus
    a JSON sidecar index used by the retriever).  With ``--inject`` (or at task
    start via :func:`prepare_task`) the top 5 matching playbooks are injected
    into the system prompt through a retriever call.

learn stats [--min-entries 3]
    Prints entry count, coverage (% of task_types with >= N entries) and the
    retrieval hit-rate observed by the retriever.

learn summarize [--since 7d] [--top 10] [--json]
    Clusters the last N task records and prints the top 10 recurring task
    signatures with median duration, median token cost and the dominant tool
    sequence.  ``--json`` emits the same data as a machine-readable document so
    the command can be driven from cron.

learn promote --signature <id> [--json]
    Writes the winning tool sequence plus its prompt fragment from that cluster
    into ``knowledge/base.jsonl`` as a *verified* entry (``confidence=1.0``,
    ``provenance="promoted"``).  Re-promoting the same signature replaces the
    previous verified entry in place.

learn prune [--below-confidence 0.6] [--stale-days 30] [--json]
    Demotes entries whose confidence falls below the threshold and archives
    entries that have not been touched for ``--stale-days`` days.  Demoted
    entries stay in the live index but are excluded from injection; archived
    entries are moved to ``.learn/archive.jsonl``.

memctl distill [--since 7d] [--dry-run] [--json]
    Runs the distillation job: groups knowledge entries by ``task_type``, merges
    near-duplicates above ``DEFAULT_SIMILARITY`` and writes the surviving
    canonical entries to ``knowledge/base.jsonl``.  Prints how many entries were
    created and merged.

memctl query "<text>" [--top-k 5] [--json] [--no-hybrid]
    Hybrid retrieval over the knowledge base: BM25 lexical scoring fused with
    cosine similarity over prompt embeddings.  Returns the top-k entries with
    their ``seen_count`` and success rate.

memctl stats [--min-entries 3] [--top 10] [--json]
    Prints entry count, coverage, and the top strategies by success rate.

memctl prune [--below 3] [--older-than 30d] [--dry-run] [--json]
    Drops entries seen fewer than ``--below`` times and entries untouched for
    longer than ``--older-than``.

``memctl query`` results are also wired into the task planner: :func:`plan_prior_context`
prepends a context block labeled ``RELEVANT PRIOR STRATEGIES`` to the prompt.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

# --------------------------------------------------------------------------- #
# Defaults
# --------------------------------------------------------------------------- #

DEFAULT_SINCE = "7d"
DEFAULT_MIN_COUNT = 3
DEFAULT_TOP = 20
INJECT_TOP = 5
KB_PATH = Path(".learn/knowledge.jsonl")
EVENTS_PATH = Path(".learn/retrieval_events.jsonl")
REPORT_DIR = Path("reports/playbooks")
DEFAULT_SIMILARITY = 0.72
EMBED_DIM = 256

# summarize / promote / prune defaults
SUMMARIZE_TOP = 10
BASE_KB_PATH = Path("knowledge/base.jsonl")
ARCHIVE_PATH = Path(".learn/archive.jsonl")
DEFAULT_BELOW_CONFIDENCE = 0.6
DEFAULT_STALE_DAYS = 30
VERIFIED_CONFIDENCE = 1.0
PROMOTED_PROVENANCE = "promoted"
DEMOTED_STATUS = "demoted"
ARCHIVED_STATUS = "archived"

INJECTION_HEADER = "## Learned playbooks (auto-injected)"

# memctl defaults
MEMCTL_TOP_K = 5
MEMCTL_DEFAULT_BELOW = 3
MEMCTL_DEFAULT_OLDER_THAN = "30d"
BM25_K1 = 1.5
BM25_B = 0.75
HYBRID_LEXICAL_WEIGHT = 0.45
HYBRID_SEMANTIC_WEIGHT = 0.55
PRIOR_STRATEGIES_HEADER = "RELEVANT PRIOR STRATEGIES"
PRIOR_STRATEGIES_MAX = 3

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_TOKEN_RE = re.compile(r"[a-z0-9]+")


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def parse_since(value: str, *, now: datetime | None = None) -> datetime:
    """Resolve a ``--since`` spec (``7d``, ``36h``, ``2w``, ISO date) to a datetime."""
    raw = (value or "").strip()
    if not raw:
        raise ValueError("empty --since value")
    match = _DURATION_RE.match(raw)
    if match:
        amount = float(match.group(1))
        delta = timedelta(seconds=amount * _UNIT_SECONDS[match.group(2)])
        return (now or datetime.now(timezone.utc)) - delta
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"unparsable --since value: {value