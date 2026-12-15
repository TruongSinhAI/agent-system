```python
#!/usr/bin/env python3
"""kb -- knowledge base CLI for the task runner.

Commands
--------
kb ingest --since 7d [--dry-run] [--dedupe]
    Scan task logs, normalize each completed task into the knowledge record
    schema, deduplicate by (prompt_hash, tool_chain) and append the result to
    knowledge/base.jsonl.

kb ingest-traces --since 7d [--min-occurrences 3] [--dry-run]
    Read the raw task execution trace log (traces/YYYY-MM-DD.jsonl), extract
    per-task records (task_type, inputs hash, tool calls made, duration_ms,
    retry_count, output_length), deduplicate by task_type + input signature and
    write structured knowledge entries to knowledge_base/entries/*.json with
    the schema {id, task_type, pattern, successful_approach, avg_duration_ms,
    confidence, source_trace_ids, created_at}. Prints a summary of how many
    new entries were created and how many duplicates were skipped.

kb stats
    Print entry count, growth rate, top task types and average reuse count per
    entry.

Both commands are registered on the main argparse entrypoint, and the task
runner exposes ``--auto-ingest`` so ingestion runs on task completion.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Paths / constants
# --------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent
LOG_DIR = REPO_ROOT / "logs" / "tasks"
KNOWLEDGE_DIR = REPO_ROOT / "knowledge"
KNOWLEDGE_FILE = KNOWLEDGE_DIR / "base.jsonl"

TRACE_DIR = REPO_ROOT / "traces"
KNOWLEDGE_BASE_DIR = REPO_ROOT / "knowledge_base"
KNOWLEDGE_ENTRIES_DIR = KNOWLEDGE_BASE_DIR / "entries"

SCHEMA_VERSION = 1
TRACE_SCHEMA_VERSION = 1

# Relative-time suffixes accepted by --since.
_DURATION_RE = re.compile(r"^(\d+)([smhdw])$")
_DURATION_UNITS = {
    "s": timedelta(seconds=1),
    "m": timedelta(minutes=1),
    "h": timedelta(hours=1),
    "d": timedelta(days=1),
    "w": timedelta(weeks=1),
}

# traces/YYYY-MM-DD.jsonl
_TRACE_FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.jsonl$")


# --------------------------------------------------------------------------
# Knowledge record schema
# --------------------------------------------------------------------------


@dataclass
class KnowledgeRecord:
    """Normalized knowledge record written to knowledge/base.jsonl."""

    record_id: str
    prompt_hash: str
    tool_chain: List[str]
    task_type: str
    prompt: str
    created_at: str
    ingested_at: str
    duration_s: float
    success: bool
    reuse_count: int = 0
    source_log: str = ""
    schema_version: int = SCHEMA_VERSION
    tags: List[str] = field(default_factory=list)

    def dedupe_key(self) -> Tuple[str, str]:
        return (self.prompt_hash, "|".join(self.tool_chain))

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)


@dataclass
class TraceTaskRecord:
    """One per-task record extracted from a raw execution trace."""

    trace_id: str
    task_type: str
    input_signature: str
    tool_calls: List[str]
    duration_ms: float
    retry_count: int
    output_length: int
    success: bool
    observed_at: str

    def dedupe_key(self) -> Tuple[str, str]:
        return (self.task_type, self.input_signature)


@dataclass
class KnowledgeEntry:
    """Structured knowledge entry written to knowledge_base/entries/*.json."""

    id: str
    task_type: str
    pattern: str
    successful_approach: str
    avg_duration_ms: float
    confidence: float
    source_trace_ids: List[str]
    created_at: str
    occurrences: int = 0
    schema_version: int = TRACE_SCHEMA_VERSION


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def parse_since(value: str) -> datetime:
    """Parse a --since value: '7d', '36h', '2w', an ISO date, or 'all'."""