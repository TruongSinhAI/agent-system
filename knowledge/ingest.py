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

Post-task capture hook (added):
  * ``capture_task(task)``            -- builds a structured capture record
    (``task_signature``, ``intent_embedding``, ``tools_invoked``,
    ``arg_patterns``, ``latency_ms``, ``token_cost``, ``retry_count``,
    ``outcome``, ``what_worked``) and upserts it into the capture store.
  * Deduplication is by cosine similarity > ``CAPTURE_DEDUP_THRESHOLD``
    (0.92); a match increments ``seen_count`` instead of appending.
  * ``capture_in_finally(task)``      -- fire-and-forget wrapper for the
    executor's ``finally`` block: 2s timeout, on-disk spill queue for
    missed/failed writes, never raises into the caller.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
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

CAPTURE_PATH = Path(os.environ.get("KB_CAPTURES", "knowledge/captures.json"))
SPILL_PATH = Path(os.environ.get("KB_SPILL", "knowledge/capture_spill.jsonl"))
CAPTURE_DEDUP_THRESHOLD = float(os.environ.get("KB_CAPTURE_DEDUP", "0.92"))
CAPTURE_TIMEOUT = float(os.environ.get("KB_CAPTURE_TIMEOUT", "2.0"))
EMBED_DIM = int(os.environ.get("KB_EMBED_DIM", "128"))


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
```

# --------------------------------------------------------------------------
# embeddings / cosine similarity
# --------------------------------------------------------------------------


def _stable_hash(text: str) -> int:
    return int(hashlib.sha256(text.encode("utf-8")).hexdigest(), 16)


def embed(text: str, dim: int = EMBED_DIM) -> List[float]:
    """Deterministic bag-of-token embedding (stable across processes)."""
    vec = [0.0] * dim
    tokens = normalize_intent(text).split()
    if not tokens:
        return vec
    for tok in tokens:
        vec[_stable_hash(tok) % dim] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if not na or not nb:
        return 0.0
    return dot / (na * nb)


# --------------------------------------------------------------------------
# post-task capture record
# --------------------------------------------------------------------------


@dataclass
class CaptureRecord:
    task_signature: str
    intent_embedding: List[float]
    tools_invoked: List[str]
    arg_patterns: Dict[str, Any]
    latency_ms: float
    token_cost: int
    retry_count: int
    outcome: str
    what_worked: str
    seen_count: int = 1
    first_seen: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    last_seen: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


def _arg_patterns(calls: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Collapse per-call arguments into shape-only patterns."""
    patterns: Dict[str, Any] = {}
    for call in calls or []:
        name = str(call.get("tool") or call.get("name") or "unknown