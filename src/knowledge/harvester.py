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
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Iterator, Sequence

log = logging.getLogger(__name__)

HARVEST_INTERVAL_TASKS = 100
HARVEST_CRON = "0 3 * * *"  # daily at 03:00

ENTRIES_PATH = "knowledge/entries.jsonl"
SIGNATURE_MIN_OCCURRENCES = 3
DEFAULT_WINDOW_DAYS = 7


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


def signature_hash(signature: str) -> str:
    return hashlib.sha256(signature.encode("utf-8", errors="replace")).hexdigest()[:16]


class Harvester:
    """Harvests recurring success patterns from completed task traces."""

    def __init__(self, execution_log, knowledge_base, embedder=None, top_n: int = 10):
        self.execution_log = execution_log
        self.knowledge_base = knowledge_base
        self.embedder = embedder
        self.top_n = top_n
        self._completed_since_last_run = 0

    # ------------------------------------------------------------------
    # Trace iteration / normalization
    # ------------------------------------------------------------------
    def _in_window(self, trace: dict, cutoff: datetime) -> bool:
        ts = trace.get("completed_at") or trace.get("started_at")
        return ts is None or ts >= cutoff

    def _iter_traces(self, days: int) -> Iterator[dict]:
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        for trace in self.execution_log.iterate():
            if not self._in_window(trace, cutoff):
                continue
            yield trace

    def _iter_completed_traces(self, days: int) -> Iterator[dict]:
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
       