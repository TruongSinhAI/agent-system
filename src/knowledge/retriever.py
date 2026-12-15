"""Semantic knowledge retrieval for the task planner.

This module provides a `SemanticKnowledgeRetriever` that embeds an incoming
task description, performs a *hybrid* retrieval over ``knowledge_base.db`` and
returns the ranked ``KnowledgeEntry`` matches together with their scores.

Retrieval is hybrid in three stages:

1. **Keyword stage** -- a BM25 index is built over each entry's *trigger
   strings* (plus title/body) and scored against the query terms.
2. **Semantic stage** -- the query is embedded and ranked against the stored
   entry embeddings with cosine similarity.
3. **Rerank stage** -- the two signals are fused and then re-ranked as
   ``0.6 * semantic + 0.4 * historical_success_rate`` (the BM25 signal is used
   as a recall booster and as a tie-breaker, so that entries which match the
   query lexically are never dropped before the fusion step).

The retriever also renders a ``RELEVANT PRIOR LESSONS`` block for the
``{{kb_context}}`` slot in ``prompts/agent_system.j2`` so that the lessons are
injected into the agent prompt *before* execution, and it appends one JSON line
per retrieval to ``data/metrics/retrieval.jsonl`` (hits **and** misses) so the
relevance threshold and the fusion weights can be tuned from real traffic.

It also provides:

* ``record_outcome(entry_id, success, duration_ms, tokens)`` -- updates the
  per-entry success statistics used to keep the knowledge base honest (and
  therefore the historical term of the reranker meaningful).
* ``TaskPlanner`` integration -- when the retriever returns ``k > 0`` results
  the planner/agent prompt is augmented with the ``RELEVANT PRIOR LESSONS``
  block and the id of the entry that informed the plan is written to the task
  record as ``kb_entry_used``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

try:  # numpy is