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

Entry log + promotion pipeline (added):
  * ``ingest_task(record)``           -- appends one JSONL line per completed
    task to ``knowledge/entries.jsonl`` with
    ``{task_id, ts, task_type, prompt_hash, tools_used[], steps, latency_ms,
    token_cost, retries, success, error_class, final_output_sha, lesson}``.
  * ``dedupe()``                      -- collapses near-identical tasks using
    the ``prompt_hash`` + ``task_type`` composite key into a single entry and
    maintains a ``seen_count`` counter.
  * ``promote()``                     -- moves every entry with
    ``seen_count >= PROMOTE_THRESHOLD`` (5) into ``knowledge/playbook.md`` as
    a reusable procedure.
  * ``install_post_hook(executor)``   -- wires ``ingest_in_finally`` onto the
    task executor so ingestion is zero-effort and never skipped;
    ``ingest_in_finally(task)`` never raises into the caller.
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

ENTRIES_PATH = Path(os.environ.get("KB_ENTRIES", "knowledge/entries.jsonl"))
PLAYBOOK_PATH = Path(os.environ.get("KB_PLAYBOOK", "knowledge/playbook.md"))
PROMOTE_THRESHOLD = int(os.environ.get("KB_PROMOTE_AT", "5"))
INGEST_TIMEOUT = float(os.environ.get("KB_INGEST_TIMEOUT", "2.0"))
INGEST_SPILL = Path(os.environ.get("KB_INGEST_SPILL", "knowledge/entries_spill.jsonl"))


# --------------------------------------------------------------------------
# intent normalization
# --------------------------------------------------------------------------

_STOPWORDS = {
    "a", "an", "the", "to", "for", "of", "and", "or", "on", "in", "with",
    "please", "