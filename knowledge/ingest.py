```python
"""Automatic knowledge-base writer for task execution.

A single record is extracted at the end of every successful task:

    (task_type, normalized_intent, tool_sequence, params, duration, output_hash)

and upserted into the knowledge store, keyed by intent similarity.

Also provides:
  * ``KnowledgeBase.ingest(record)``  -- the upsert entry point
  * ``consolidate()``                 -- nightly clustering / promotion job
  * ``backfill_today()``              -- seeds the store from today's task log

Trace-to-knowledge pipeline (added):
  * ``write_trace(task)``             -- serializes one completed task into
    ``knowledge/traces/<date>/<task_id>.json`` (spec, tool-call sequence,
    inputs/outputs, total latency, token counts).
  * ``Ingestor``                      -- normalizes each trace's tool-call
    sequence into a signature (``fetch->parse->validate->emit``), groups
    traces by signature and emits a KB entry once a signature has been seen
    ``>= MIN_SIGNATURE_HITS`` (3) times.
  * ``python -m knowledge.ingest --since 7d`` -- CLI entry point, also wired
    to a nightly cron entry via ``install_cron()`` / ``CRON_ENTRY``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

KB_PATH = Path(os.environ.get("KB_PATH", "knowledge/kb.json"))
TASK_LOG = Path(os.environ.get("TASK_LOG", "logs/tasks.jsonl"))
SIMILARITY_THRESHOLD = float(os.environ.get("KB_SIMILARITY", "0.86"))
VERIFIED_THRESHOLD = int(os.environ.get("KB_VERIFIED_AT", "3"))

TRACE_DIR = Path(os.environ.get("KB_TRACES", "knowledge/traces"))
PATTERN_PATH = Path(os.environ.get("KB_PATTERNS", "knowledge/patterns.json"))
MIN_SIGNATURE_HITS = int(os.environ.get("KB_MIN_SIGNATURE_HITS", "3"))
DEFAULT_SINCE = os.environ.get("KB_INGEST_SINCE", "7d")


# --------------------------------------------------------------------------
# intent normalization
# --------------------------------------------------------------------------

_STOPWORDS = {
    "a", "an", "the", "to", "for", "of", "and", "or", "on", "in", "with",
    "please", "me", "my", "it", "this", "that", "do", "does", "can", "you",
}


def normalize_intent(text: str) -> str:
    """Reduce free-form task text to a stable, comparable intent key."""
    text = (text or "").lower()
    text = re.sub(r"[^a-z0-9\s\-_/]", " ", text)
    tokens = [t for t in text.split() if t not in _STOPWORDS]
    return " ".join(tokens).strip()


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


# --------------------------------------------------------------------------
# record
# --------------------------------------------------------------------------


@dataclass
class KBRecord:
    task_type: str
    normalized_intent: str
    tool_sequence: List[str]
    params: Dict[str, Any]
    duration: float
    output_hash: str
    seen: int = 1
    status: str = "candidate"          #