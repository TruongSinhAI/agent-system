"""Success-pattern harvesting.

Walks the execution log for completed task traces, normalizes each trace into
a compact record, clusters records by task_type using embedding similarity, and
promotes the highest-frequency clusters into the knowledge base as
``success_pattern`` entries.

Scheduled on a daily cron and additionally after every 100th completed task.

The same harvest is exposed as a CLI command::

    kb harvest --days 7 --min-count 3 --out knowledge/entries.jsonl

which scans the task execution log for the last N days, groups tasks by a
normalized signature (task_type + tool sequence + input schema), and emits
candidate knowledge entries for every signature seen at least ``--min-count``
times. Entries are deduplicated against existing entries by signature hash; on
collision the counters are merged instead of appending a duplicate row.

Nightly job
-----------

In addition to the ad-hoc CLI harvest, a nightly job runs::

    kb harvest --window 24h --min-support 3

It groups the previous 24 hours of task traces by
``(task_type, normalized action signature)``, emits a new knowledge entry when a
signature appears at least ``--min-support`` (3) times, and, for signatures that
already exist in the knowledge base, increments ``hits`` and raises confidence
via a Beta posterior ``(hits + 1) / (hits + support + 2)``. Entries whose
confidence falls below 0.4 and which have seen no hits for 30 days are moved to
``knowledge/archive.jsonl`` rather than deleted. The job is registered in the
scheduler as a cron entry at 02:00 and supports ``--dry-run``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Iterator, Sequence

log = logging.getLogger(__name__)

HARVEST_INTERVAL_TASKS = 100
HARVEST_CRON = "0 3 * * *"  # daily at 03:00
HARVEST_NIGHTLY_CRON = "0 2 * * *"  # nightly harvest at 02:00

ENTRIES_PATH = "knowledge/entries.jsonl"
ARCHIVE_PATH = "knowledge/archive.jsonl"
SIGNATURE_MIN_OCCURRENCES = 3
DEFAULT_WINDOW_DAYS = 7
DEFAULT_WINDOW = "24h"
DEFAULT_MIN_SUPPORT = 3

ARCHIVE_CONFIDENCE_FLOOR = 0.4
ARCHIVE_IDLE_DAYS = 30

BETA_PRIOR_HITS = 1
BETA_PRIOR_SUPPORT = 2

_WINDOW_RE = re.compile(r"^\s*(\d+)\s*([smhd])\s*$", re.IGNORECASE)
_WINDOW_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


def parse_window(spec: str) -> timedelta:
    """Parse a window spec such as ``24h``, ``30m`` or ``7d`` into a timedelta."""
    match = _WINDOW_RE.match(str(spec))
    if not match:
        raise ValueError(f"invalid harvest window: {spec!r}")
    return timedelta(**{_WINDOW_UNITS[match.group(2).lower()]: int(match.group(1))})


def beta_confidence(hits: int, support: int) -> float:
    """Beta posterior mean for a signature: (hits + 1) / (hits + support + 2)."""
    return (hits + BETA_PRIOR_HITS) / (hits + support + BETA_PRIOR_SUPPORT)


@dataclass(frozen=True)
class TraceRecord:
    """Normalized view of one completed task trace."""

    task_type: str
    prompt_template: str
    tool_sequence: tuple[str, ...]
    duration_ms: int
    token_cost: int
    output_checksum: str
    task_id: str = field(compare=False, default="")

    def as_dict(self) -> dict:
        return {
            "task_type": self.task_type,
            "prompt_template": self.prompt_template,
            "tool_sequence": list(self.tool_sequence),
            "duration_ms": self.duration_ms,
            "token_cost": self.token_cost,
            "output_checksum": self.output_checksum,
        }


@dataclass
class SignatureGroup:
    """All traces in a window sharing one (task_type, action signature)."""

    task_type: str
    signature: str
    traces: list[dict] = field(default_factory=list)

    @property
    def support(self) -> int:
        return len(self.traces)

    @property
    def hash(self) -> str:
        return signature_hash(self.signature)

    def last_seen(self) -> datetime | None:
        stamps = [t.get("completed_at") or t.get("started_at") for t in self.traces]
        stamps = [s for s in stamps if isinstance(s, datetime)]
        return max(stamps) if stamps else None


def _tool_sequence_of(trace: dict) -> tuple[str, ...]:
    steps = trace.get("tool_sequence") or trace.get("steps") or []
    return tuple(s.get("tool", str(s)) if isinstance(s, dict) else str(s) for s in steps)


def _input_schema_of(trace: dict) -> str:
    """Normalized input schema fingerprint for a trace."""
    schema = trace.get("input_schema")
    if isinstance(schema, dict):
        fields = sorted(str(k) for k in schema)
    elif isinstance(schema, (list, tuple, set)):
        fields = sorted(str(f) for f in schema)
    else:
        payload = trace.get("input") or trace.get("params") or {}
        fields = sorted(str(k) for k in payload) if isinstance(payload, dict) else []
    return ",".join(fields)


def normalize_signature(trace: dict) -> str:
    """task_type + tool sequence + input schema, in a stable comparable form."""
    return "|".join(
        (
            str(trace.get("task_type", "unknown")),
            ">".join(_tool_sequence_of(trace)),
            "in(" + _input_schema_of(trace) + ")",
        )
    )


def action_key(trace: dict) -> tuple[str, str]:
    """Grouping key for the nightly harvest: (task_type, action signature)."""
    return (str(trace.get("task_type", "unknown")), normalize_signature(trace))


def signature_hash(signature: str) -> str:
    return hashlib.sha256(signature.encode("utf-8", errors="replace")).hexdigest()[:16]


class Harvester:
    """Harvests recurring success