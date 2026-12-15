```python
#!/usr/bin/env python3
"""
knowledge/bootstrap.py — knowledge-base bootstrap pipeline.

Problem
-------
The knowledge base (KB) is empty: 0 entries, while ~1152 tasks/day succeed.
Successful work is therefore being thrown away. This module:

  1. installs a post-task hook that auto-extracts
     (task_type, input_signature, tool_sequence, duration, output_hash)
     from every completed task and appends it to knowledge/entries/*.jsonl
  2. seeds the KB with a starter taxonomy (6 categories) plus a schema
     definition for entries
  3. backfills the last 7 days of task logs so the KB is not empty
     going forward

Layout
------
  knowledge/
    schema.json              # entry schema definition
    taxonomy.json            # starter taxonomy, 6 categories
    entries/
      <category>.jsonl       # one JSON object per line, per category
  logs/tasks-YYYY-MM-DD.jsonl
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, asdict, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

# --------------------------------------------------------------------------
# paths
# --------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent
KB_DIR = ROOT / "knowledge"
ENTRIES_DIR = KB_DIR / "entries"
LOG_DIR = ROOT / "logs"
SCHEMA_PATH = KB_DIR / "schema.json"
TAXONOMY_PATH = KB_DIR / "taxonomy.json"

BACKFILL_DAYS = 7

# --------------------------------------------------------------------------
# schema definition
# --------------------------------------------------------------------------

SCHEMA: dict[str, Any] = {
    "name": "kb_entry",
    "version": 1,
    "description": "One extracted pattern from a successful task.",
    "fields": {
        "id": {
            "type": "string",
            "description": "Stable entry id: sha1 of (category, pattern)[:16].",
        },
        "category": {
            "type": "string",
            "enum": [
                "data_fetch",
                "transform",
                "validate",
                "notify",
                "retry",
                "escalate",
            ],
            "description": "Taxonomy category the pattern belongs to.",
        },
        "pattern": {
            "type": "string",
            "description": (
                "Canonical pattern key: task_type|input_signature|"
                "tool_sequence joined by '>'."
            ),
        },
        "success_count": {
            "type": "integer",
            "minimum": 1,
            "description": "Number of successful tasks folded into this entry.",
        },
        "last_used": {
            "type": "string",
            "format": "date-time",
            "description": "ISO-8601 UTC timestamp of most recent success.",
        },
        "avg_latency_ms": {
            "type": "number",
            "minimum": 0,
            "description": "Mean duration in milliseconds across successes.",
        },
    },
    "required": [
        "id",
        "category",
        "pattern",
        "success_count",
        "last_used",
        "avg_latency_ms",
    ],
    "additional": {
        "output_hashes": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Distinct output_hash values seen for this pattern.",
        }
    },
}

# --------------------------------------------------------------------------
# starter taxonomy — 6 categories
# --------------------------------------------------------------------------

TAXONOMY: dict[str, Any] = {
    "version": 1,
    "categories": {
        "data_fetch": {
            "description": "Pull records from an external source or store.",
            "tools_hint": ["http.get", "sql.query", "s3.read"],
        },
        "transform": {
            "description": "Reshape, join, aggregate or encode fetched data.",
            "tools_hint": ["map", "join", "aggregate", "encode"],
        },
        "validate": {
            "description": "Assert invariants, schemas or thresholds.",
            "tools_hint": ["schema.check", "assert", "diff"],
        },
        "notify": {
            "description": "Emit a message to a human or downstream system.",
            "tools_hint": ["slack.post", "email.send", "webhook.post"],
        },
        "retry": {
            "description": "Re-attempt a previously failed step with backoff.",
            "tools_hint": ["sleep", "retry", "backoff"],
        },
        "escalate": {
            "description": "Hand off to a human or higher-priority queue.",
            "tools_hint": ["page", "ticket.open", "handoff"],
        },
    },
}

VALID_CATEGORIES = tuple(TAXONOMY["categories"].keys())

# task_type -> category, used by the extractor to bucket entries
TASK_TYPE_TO_CATEGORY: dict[str, str] = {
    "fetch": "data_fetch",
    "ingest": "data_fetch",
    "scrape": "data_fetch",
    "transform": "transform",
    "map": "transform",
    "join": "transform",
    "aggregate": "transform",
    "validate": "validate",
    "check": "validate",
    "notify": "notify",
    "post": "notify",
    "email": "notify",
    "retry": "retry",
    "backoff": "retry",
    "escalate": "escalate",
    "handoff": "escalate",
}

# --------------------------------------------------------------------------
# entry model
# --------------------------------------------------------------------------


@dataclass
class Entry:
    id: str
    category: str
    pattern: str
    success_count: int
    last_used: str
    avg_latency_ms: float
    output_hashes: list[str] = field(default_factory=list)

    def validate(self) -> None:
        if self.category not in VALID_CATEGORIES:
            raise ValueError(f"unknown category {self.category!r}")
        if self.success_count < 1:
            raise ValueError("success_count must be >= 1")
        if self.avg_latency_ms < 0:
            raise ValueError("avg_latency_ms must be >= 0")


def make_id(category: str, pattern: str) -> str:
    return hashlib.sha1(f"{category}\x00{pattern}".encode()).hexdigest()[:16]


# --------------------------------------------------------------------------
# extraction
# --------------------------------------------------------------------------


def input_signature(payload: Any) -> str:
    """Stable, low-cardinality signature of a task's input."""
    if isinstance(payload, dict):
        keys = sorted(str(k) for k in payload.keys())
    elif isinstance(payload, (list, tuple)):
        keys = [f"n={len(payload)}"]
    else:
        keys = [type(payload).__name__]
    return ",".join(keys) or "empty"


def output_hash(result: Any) -> str:
    blob = json.dumps(result, sort_keys=True, default=str).encode()
    return hashlib.sha256(blob).hexdigest()[:32]


def classify(task_type: str, tool_sequence: Iterable[str]) -> str:
    tt = (task_type or "").lower()
    if tt in TASK_TYPE_TO_CATEGORY:
        return TASK_TYPE_TO_CATEGORY[tt]
    for tool in tool_sequence:
        head = str(tool).split(".")[0].lower()
        if head in TASK_TYPE_TO_CATEGORY:
            return TASK_TYPE_TO_CATEGORY[head]
    return "transform"


def extract(task: dict[str, Any]) -> Entry:
    """Auto-extract a KB entry from a completed task record."""
    task_type = str(task.get("task_type", "unknown"))
    tools = [str(t) for t in (task.get("tools") or task.get("tool_sequence") or [])]
    category = classify(task_type, tools)
    pattern = "|".join(
        [task_type, input_signature(task.get("input")), ">".join(tools) or "none"]
    )
    duration_ms = float(task.get("duration_ms", 0.0))
    ts = task.get("finished_at") or task.get("ts") or datetime.now(
        timezone.utc
    ).isoformat()
    return Entry(
        id=make_id(category, pattern),
        category=category,
        pattern=pattern,
        success_count=1,
        last_used=str(ts),