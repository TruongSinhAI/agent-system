"""Post-task knowledge extraction hook.

Runs after every *successful* task, parses the execution trace, distills a
reusable "learning" record with a cheap local LLM pass, deduplicates it
against the existing knowledge base by semantic similarity (cosine
threshold ``0.85``), and persists it to ``data/kb.sqlite`` behind an FTS5
index.  Every reuse of a promoted entry bumps its *confidence counter*.

Candidate staging
-----------------
Every successful task also emits a *candidate* KB entry::

    {task_type, inputs_hash, prompt_version, tool_chain,
     duration_ms, tokens, output_schema, confidence}

Candidates land in the ``kb_candidates`` staging table, keyed by a signature
hash of ``task_type + tool_chain``.  A candidate is promoted into the main
knowledge base (``knowledge``) once the same signature has been observed
``>= 3`` times (``DEFAULT_CANDIDATE_PROMOTE_COUNT``); further occurrences only
bump the counter and refresh the aggregate statistics.

Prior art retrieval
-------------------
At task *start* the hook looks up the ``DEFAULT_PRIOR_ART_K`` (3) nearest
knowledge entries for the incoming prompt/inputs and injects them into the
prompt under a ``## Prior art`` block via ``inject_prior_art``.

Seeding
-------
The KB ships empty.  ``seed_knowledge_base`` back-fills it from the last
``SEED_WINDOW_DAYS`` (7) days of the ``SEED_TRACE_COUNT`` (1299) task traces
so that the first task already has prior art to work with.

The hook is wired into the task executor's completion path --
``src/core/executor.py``, immediately after ``status = success`` is set -- via
``install_auto_extract(runner, cfg)`` or by calling ``post_task_hook`` directly.

Public surface
--------------
``extract_and_store(task_record)``   -- the hook itself (idempotent, never raises)
``post_task_hook(task_record)``      -- candidate-emitting completion hook
``pre_task_hook(task_record)``       -- prior-art-injecting start hook
``KnowledgeExtractor``               -- injectable/ configurable implementation
``KnowledgeStore``                   -- sqlite/ FTS5 persistence + staging table
``install_auto_extract(runner, cfg)``-- wires both hooks into a task runner
``retrieve_prior_art(query, k)``     -- top-k nearest knowledge entries
``inject_prior_art(prompt, records)``-- renders prior art into a prompt
``seed_knowledge_base(traces, cfg)`` -- back-fill from recent task traces
``search(query, k)``                 -- FTS5 retrieval helper

Config
------
    knowledge:
      auto_extract: true          # master switch
      db_path: data/kb.sqlite
      similarity_threshold: 0.85  # cosine dedup/ retrieval threshold
      candidate_promote_count: 3  # occurrences needed to promote
      prior_art_k: 3              # entries injected at task start
      reuse_confidence_step: 0.05 # confidence bump per reuse
      seed:
        window_days: 7
        max_traces: 1299
        trace_glob: traces/*.jsonl
      embedding:
        provider: local           # local | http
        base_url: http://127.0.0.1:11434/v1
        model: nomic-embed-text
        dim: 384
      llm:
        base_url: http://127.0.0.1:11434/v1
        model: llama3.2:3b
        max_tokens: 400
        temperature: 0.1
      max_tags: 8
      min_confidence: 0.0         # below this, drop the learning
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

log = logging.getLogger("knowledge")

__all__ = [
    "extract_and_store",
    "post_task_hook",
    "pre_task_hook",
    "KnowledgeExtractor",
    "KnowledgeStore",
    "install_auto_extract",
    "retrieve_prior_art",
    "inject_prior_art",
    "seed_knowledge_base",
    "search",
    "LearningRecord",
    "CandidateRecord",
    "TraceSummary",
]

DEFAULT_DB_PATH = "data/kb.sqlite"
DEFAULT_SIMILARITY_THRESHOLD = 0.85
DEFAULT_EMBED_DIM = 384
DEFAULT_CANDIDATE_PROMOTE_COUNT = 3
DEFAULT_PRIOR_ART_K = 3
DEFAULT_REUSE_CONFIDENCE_STEP = 0.05
SEED_WINDOW_DAYS = 7
SEED_TRACE_COUNT = 1299
SCHEMA_VERSION = 3

_CANDIDATE_FIELDS = (
    "task_type",
    "inputs_hash",
    "prompt_version",
    "tool_chain",
    "duration_ms",
    "tokens",
    "output_schema",
    "confidence",
)

PRIOR_ART_HEADER = "## Prior art"


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _