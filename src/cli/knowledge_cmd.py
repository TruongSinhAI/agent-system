```python
"""`knowledge` CLI command group.

Provides four subcommands:

    knowledge query "<text>" [--top-k 5]
        Ranked retrieval over the portable knowledge base using a
        TF-IDF/BM25 score computed over the ``task_type`` and ``approach``
        fields of each entry.

    knowledge stats
        Entry count, the top 10 most-hit entries, and coverage by
        ``task_type``. The result is rendered into the daily summary report
        by ``render_daily_summary``.

    knowledge export --format json|md
        Serialise the whole knowledge base as JSON or as Markdown.

    knowledge prune --below-hits 0 --older-than 90d
        Drop entries that have been hit fewer than ``--below-hits`` times and
        that have not been touched for longer than ``--older-than``.

`knowledge prune` is also wired into the nightly maintenance job so that
low-hit decay happens without human intervention.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Sequence

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

#: Default number of hits returned by `knowledge query`.
DEFAULT_TOP_K = 5

#: BM25 saturation and length-normalisation constants.
BM25_K1 = 1.5
BM25_B = 0.75

#: Fields of an entry that contribute to the retrieval score.
SCORED_FIELDS = ("task_type", "approach")

#: Base file that holds the portable knowledge base.
BASE_FILENAME = "base.jsonl"

#: Number of entries shown by the "most-hit" section of `knowledge stats`.
STATS_TOP_N = 10

#: Accepted values for `knowledge export --format`.
EXPORT_FORMATS = ("json", "md")

#: Defaults for `knowledge prune`.
DEFAULT_PRUNE_BELOW_HITS = 0
DEFAULT_PRUNE_OLDER_THAN_DAYS = 90

#: Traces newer than this are considered "recent" by the curator.
RECENT_TRACE_WINDOW_DAYS = 14

#: Token splitter shared by indexing and querying.
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")

#: Duration suffix accepted by `--older-than` (e.g. ``90d``, ``12h``, ``4w``).
_DURATION_RE = re.compile(r"^\s*(\d+)\s*([dhwm])\s*$", re.IGNORECASE)

_DURATION_UNIT_DAYS = {"d": 1, "w": 7, "h": 1 / 24, "m": 30}


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------


@dataclass
class KnowledgeEntry:
    """A single record in the portable knowledge base."""

    id: str
    text: str = ""
    task_type: str = ""
    approach: str = ""
    tags: list[str] = field(default_factory=list)
    source: str = ""
    hits: int = 0
    outcome_changed: int = 0
    created_at: str = ""
    updated_at: str = ""
    last_hit_at: str = ""

    # -- serialisation -----------------------------------------------------

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "text": self.text,
            "task_type": self.task_type,
            "approach": self.approach,
            "tags": list(self.tags),
            "source": self.source,
            "hits": self.hits,
            "outcome_changed": self.outcome_changed,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_hit_at": self.last_hit_at,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "KnowledgeEntry":
        return cls(
            id=str(raw.get("id", "")),
            text=str(raw.get("text", "")),
            task_type=str(raw.get("task_type", "")),
            approach=str(raw.get("approach", "")),
            tags=[str(t) for t in raw.get("tags", []) or []],
            source=str(raw.get("source", "")),
            hits=int(raw.get("hits", 0) or 0),
            outcome_changed=int(raw.get("outcome_changed", 0) or 0),
            created_at=str(raw.get("created_at", "")),
            updated_at=str(raw.get("updated_at", "")),
            last_hit_at=str(raw.get("last_hit_at", "")),
        )

    # -- helpers -----------------------------------------------------------

    def scored_text(self) -> str:
        """The concatenation of the fields that feed the retrieval score."""
        return " ".join(getattr(self, name) for name in SCORED_FIELDS)

    def last_touched(self) -> datetime:
        """Most recent of ``last_hit_at``/``updated_at``/``created_at``."""
        for value in (self.last_hit_at, self.updated_at, self.created_at):
            parsed = _parse_datetime(value)
            if parsed is not None:
                return parsed
        return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def base_path(root: str | None = None) -> str:
    """Absolute path of ``base.jsonl``."""
    directory = root or os.environ.get("KNOWLEDGE_HOME") or os.getcwd()
    return os.path.join(directory, BASE_FILENAME)


def load_entries(path: str | None = None) -> list[KnowledgeEntry]:
    """Read the knowledge base, skipping malformed lines."""
    path = path or base_path()
    entries: list[KnowledgeEntry] = []
    if not os.path.exists(path):
        return entries
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(raw, dict):
                entries.append(KnowledgeEntry.from_dict(raw))
    return entries


def save_entries(entries: Sequence[KnowledgeEntry], path: str | None = None) -> None:
    """Atomically rewrite the knowledge base."""
    path = path or base_path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry.to_dict(), sort_keys=True) + "\n")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


def tokenize(text: str) -> list[str]:
    return [token.lower() for token in _TOKEN_RE.findall(text or "")]


def _inverse_document_frequency(documents: Sequence[list[str]]) -> dict[str, float]:
    total = len(documents) or 1
    counts: Counter[str] = Counter()
    for tokens in documents:
        counts.update(set(tokens))
    return {term: math.log(1.