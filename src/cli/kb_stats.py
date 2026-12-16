`kb-stats` / `kb stats` and `kb export` CLI commands.

Prints knowledge-base health statistics:

* entry count by type (``failure``, ``success_pattern``, ``fact``)
* top 10 retrieved-entry hit counts
* retrieval precision proxy (share of retrieved entries cited in the final answer)
* stale entries (never retrieved in the last 30 days)
* duplicate / near-duplicate clusters

``kb stats`` additionally prints a table of entry count, the top 10 recurring
task types, average duration and average token cost per task type, plus a
``reuse candidates`` column listing task types seen at least 20 times that have
no cached template.

``kb stats`` is also registered as a first-class subcommand of the main CLI and
prints the dashboard-facing summary:

* total entries in the knowledge base
* entries added in the last 24h and last 7d
* top 10 most-reused task signatures (signature = normalised task type)
* average duration per ``task_type``
* ``coverage`` = (tasks with a matching KB entry) / (total tasks)

``--json`` emits the same figures as a single JSON object for dashboard
consumption, and ``--prune --older-than 30d`` archives (moves out of the live
store) every entry older than the given window.

``kb export --format jsonl`` writes one normalised JSON object per entry.

Register with::

    from src.cli.commands.kb_stats import register
    register(subparsers)

and invoke as::

    kb-stats [--window 7d] [--json] [--stale-window 30d] [--top 10]
    kb stats [--window 7d] [--group-by task_type] [--top 10] [--json]
    kb stats [--json] [--prune] [--older-than 30d] [--top 10]
    kb export [--format jsonl] [--window 7d] [--out PATH]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

ENTRY_TYPES: Tuple[str, ...] = ("failure", "success_pattern", "fact")

DEFAULT_WINDOW = "7d"
DEFAULT_STALE_WINDOW = "30d"
DEFAULT_TOP_N = 10
NEAR_DUP_THRESHOLD = 0.85
REUSE_CANDIDATE_THRESHOLD = 20
DEFAULT_GROUP_BY = "task_type"
DEFAULT_EXPORT_FORMAT = "jsonl"
EXPORT_FORMATS: Tuple[str, ...] = ("jsonl", "json")

COLD_START_THRESHOLD = 50
RETRIEVAL_LOG_NAME = "retrieval_log.jsonl"
ARCHIVE_NAME = "archived.jsonl"

SHORT_WINDOW = "24h"
LONG_WINDOW = "7d"
DEFAULT_PRUNE_WINDOW = "30d"

_UNIT_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}


# --------------------------------------------------------------------------- #
# window parsing
# --------------------------------------------------------------------------- #
def parse_window(value: str) -> timedelta:
    """Parse a human window such as ``7d``, ``24h``, ``30m`` or ``1w``."""
    text = (value or "").strip().lower()
    if not text:
        raise ValueError("empty window")
    if text[-1] in _UNIT_SECONDS:
        unit, number = text[-1], text[:-1]
    else:
        unit, number = "d", text
    try:
        amount = float(number)
    except ValueError as exc:  # pragma: no cover - argparse surfaces this
        raise ValueError(f"invalid window {value!r}") from exc
    return timedelta(seconds=amount * _UNIT_SECONDS[unit])


def _parse_timestamp(value: Any) -> Optional[datetime]:
    """Best-effort ISO-8601 parsing; returns an aware UTC datetime or ``None``."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _normalise_signature(task_type: Any) -> str:
    """Normalise a task type into a reusable signature key."""
    text = str(task_type or "unknown").strip().lower()
    if not text:
        return "unknown"
    return " ".join(text.split())


# --------------------------------------------------------------------------- #
# records
# --------------------------------------------------------------------------- #
@dataclass
class KBEntry:
    """A single knowledge-base entry."""

    entry_id: str
    entry_type: str
    created_at: Optional[datetime] = None
    task_type: Optional[str] = None
    signature: str = "unknown"
    hits: int = 0
    raw: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> "KBEntry":
        task_type = payload.get("task_type") or payload.get("taskType")
        return cls(
            entry_id=str(payload.get("id") or payload.get("entry_id") or ""),
            entry_type=str(payload.get("type") or "fact"),
            created_at=_parse_timestamp(
                payload.get("created_at") or payload.get("createdAt")
            ),
            task_type=task_type,
            signature=_normalise_signature(task_type),
            hits=int(payload.get("hits") or 0),
            raw=dict(payload),
        )


@dataclass
class TaskRecord:
    """A completed task used to compute coverage and duration averages."""

    task_id: str
    task_type: str
    signature: str
    duration_s: Optional[float] = None
    matched_entry_id: Optional[str] = None


# --------------------------------------------------------------------------- #
# stats computation
# --------------------------------------------------------------------------- #
@dataclass
class StatsSummary:
    """Aggregated figures printed by ``