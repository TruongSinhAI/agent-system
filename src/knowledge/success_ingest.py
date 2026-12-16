```python
"""
Post-task knowledge extraction and ingestion.

Runs on EVERY completed task (successes included, not only failures).

Pipeline
--------
1. Extract from the task record:
     - task intent            (raw natural-language request)
     - tool / action sequence (ordered action trace)
     - final artifacts        (files, messages, side effects)
     - outcome metrics        (tokens, wall-clock time, self-corrections)
2. Normalize the intent into a canonical query string.
3. Embed the canonical query and upsert into the knowledge base with the schema:
       {
         id, canonical_intent, embedding, action_trace,
         outcome_metrics, created_at, hit_count, last_hit_at
       }
4. Deduplicate by cosine similarity > 0.92 against existing entries;
   a near-duplicate increments ``hit_count`` / ``last_hit_at`` instead of
   creating a new row.

Automatic post-task hook
------------------------
``PostTaskIngestHook`` is wired into the task executor's completion callback so
that every successful task immediately produces a structured knowledge entry
capturing:

    - task_type / intent
    - the exact tool / agent chain used (ordered, with per-step status)
    - the input signature (normalized, order-stable parameter digest)
    - duration and token cost
    - a one-line "why it worked" summary

Entries are deduplicated by ``dedupe_key = sha1(task_type + tool_chain)``; a
repeat of the same key increments ``seen_count`` (and refreshes
``last_seen_at`` / rolling cost averages) instead of creating a new row. At
96 tasks/day this yields ~96 entries/day, collapsing to far fewer distinct rows.

Success ingestor
----------------
``SuccessIngestor`` is a second post-task hook that writes at most ONE KB entry
per completed task, and only when the trace carries a reusable signal:

    - a unique tool sequence (never seen for this task type),
    - non-default parameters (an override against the default parameter set), or
    - a task type seen fewer than ``novelty_hit_limit`` (3) times before.

Entry schema:

    {
      id, task_signature, strategy_summary, tool_sequence,
      params_overrides, outcome, created_at, hit_count, last_hit_at, confidence
    }

``task_signature`` is sha1(normalized task text + tool sequence); normalization
strips ids, paths and numbers first so that near-identical tasks cluster onto
the same signature. A signature collision never creates a new row: it increments
``hit_count`` and refreshes ``last_hit_at``.

Public API
----------
    ingest_success(task_record) -> kb_entry_id
    KBIngestWorker              -> background worker, batched every 60s
    PostTaskIngestHook          -> synchronous completion callback
    SuccessIngestor             -> signal-gated post-task hook (<=1 entry/task)
    wire_completion_callback(executor, hook) -> executor

Example
-------
    kb = KnowledgeBase(conn)
    ingest_success(task_record, kb=kb)

    hook = PostTaskIngestHook(kb)
    wire_completion_callback(executor, hook)

    ingestor = SuccessIngestor(kb, novelty_hit_limit=3)
    wire_completion_callback(executor, ingestor)

    worker = KBIngestWorker(kb, batch_interval=60.0)
    worker.start()
    ...
    worker.submit(task_record)
    worker.stop()
"""

from __future__ import annotations

import hashlib
import json
import math
import queue
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_EMBEDDING_DIM = 384
DEFAULT_SIMILARITY_THRESHOLD = 0.92