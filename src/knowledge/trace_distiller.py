"""Automatic trace-to-knowledge distillation pipeline.

Every completed task emits a structured trace record to
``.traces/YYYY-MM-DD/<task_id>.json``::

    {
      "schema_version": 1,
      "task_id": "<uuid>",
      "ts": "2024-05-11T02:00:00Z",
      "task_signature": "<normalized prompt hash>:<tool sequence>",
      "tools_used": ["read_file", "edit_file"],
      "latency_ms": 1834,
      "token_cost": 5120,
      "output_hash": "sha256:...",
      "self_score": 0.82
    }

The distiller scans the successful traces (``self_score >= --min-score``),
clusters them by tool-call sequence similarity -- Jaccard overlap on tool
names combined with cosine similarity on a hashed intent embedding -- keeps
every cluster with ``>= --min-occurrences`` successes, and promotes each
surviving cluster to one KB entry::

    {
      "id": "kb-<signature prefix>",
      "title": "<human readable cluster title>",
      "task_class": "<intent class>",
      "trigger_signature": "<normalized intent + tool sequence>",
      "winning_strategy": "<highest scoring strategy summary>",
      "params": {"min_latency_ms": ..., "max_token_cost": ...},
      "verified_at": "2024-05-11T02:00:00Z",
      "source_trace_ids": ["...", "..."],
      "reuse_count": 7
    }

Entries are written one per cluster to ``knowledge/entries/<slug>.md`` with
the schema above as YAML front matter. At most ``--max-entries`` (default 50)
entries are written per run, highest ``reuse_count`` first.

Nightly invocation::

    python -m src.knowledge.trace_distiller --min-occurrences 3

CLI invocation::

    kb distill --since 7d --min-occurrences 3 --max-entries 50 --dry-run

End-of-day distillation
-----------------------

``TraceDistiller`` is the scheduled entry point. It is installed as a cron
job at 23:45 local time (``END_OF_DAY_CRON``) and runs over *all* completed
task traces for the day, extracting one structured knowledge record per
distinct workflow::

    {
      "task_type": "refactor",
      "input_signature": "<normalized prompt hash>",
      "tool_sequence": ["read_file", "edit_file", "run_tests"],
      "duration_ms": 1834,
      "token_cost": 5120,
      "output_hash": "sha256:..."
    }

Each extracted record is emitted into ``kb/entries/*.jsonl`` using the
knowledge-base record schema::

    {
      "id": "kb-<16 hex>",
      "kind": "pattern" | "procedure" | "fact",
      "trigger": "<task_type>:<tool_sequence joined by '>'>",
      "payload": {
        "task_type": ..., "input_signature": ..., "tool_sequence": [...],
        "duration_ms": ..., "token_cost": ..., "output_hash": ...
      },
      "confidence": 0.82,
      "source_task_ids": ["...", "..."],
      "created_at": "2024-05-11T23:45:00Z"
    }

Records are deduplicated by the hash of ``task_type + tool_sequence``: a
repeated identical workflow collapses into the existing entry, whose
``occurrence_count`` is incremented and whose ``source_task_ids`` /
``confidence`` are updated instead of writing a duplicate line. The first
batch is seeded from today's 482 completed tasks so the knowledge base is
never empty (``--seed-today``).
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import math
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

TRACES_DIR = Path(os.environ.get("TRACES_DIR", ".traces"))
KNOWLEDGE_DIR = Path(os.environ.get("KNOWLEDGE_DIR", "knowledge"))
KB_ENTRIES_DIR = Path(os.environ.get("KB_ENTRIES_DIR", "kb/entries"))
ENTRIES_DIR = KNOWLEDGE_DIR / "entries"
INBOX_PATH = KNOWLEDGE_DIR / "inbox.jsonl"
ENTRIES_PATH = KNOWLEDGE_DIR / "entries.jsonl"

SCHEMA_VERSION = 1
KB_SCHEMA_VERSION = 1
_SINCE_RE = re.compile(r"^(\d+)\s*([smhdw])$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}

# Clustering thresholds and defaults.
EMBED_DIM = 256
JACCARD_THRESHOLD = 0.6
COSINE_THRESHOLD = 0.75
MIN_OCCURRENCES = 3
MAX_ENTRIES = 50
MIN_SCORE = 0.0

# End-of-day schedule and seeding defaults.
END_OF_DAY_CRON = "45 23 * * *"
END_OF_DAY_HOUR = 23
END_OF_DAY_MINUTE = 45
SEED_TASK_COUNT = 482

KIND_PATTERN = "pattern"
KIND_PROCEDURE = "procedure"
KIND_FACT = "fact"
_VALID_KINDS = (KIND_PATTERN, KIND_PROCEDURE, KIND_FACT)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _utcnow() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _iso(ts: _dt.datetime) -> str:
    return ts.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_prompt(prompt: str) -> str:
    """Normalize a prompt before hashing.

    Lowercases, collapses whitespace, strips trailing punctuation and masks
    opaque identifiers (uuids, hex blobs, paths, numbers) so that semantically
    identical tasks collapse onto one signature.
    """
    text = prompt.strip().lower()
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"[\"'`]+", "", text)
