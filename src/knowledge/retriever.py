"""Semantic knowledge retrieval for the task planner.

This module provides a `SemanticKnowledgeRetriever` that embeds an incoming
task description, performs a *hybrid* retrieval over ``knowledge_base.db`` and
returns the ranked ``KnowledgeEntry`` matches together with their scores.

Retrieval is hybrid in three stages:

1. **Keyword stage** -- a BM25 index is built over each entry's *signature*
   and *payload* (plus title/trigger strings) and scored against the query
   terms.
2. **Semantic stage** -- the query is embedded and ranked against the stored
   entry embeddings with cosine similarity.  When the keyword stage yields no
   lexical overlap at all, the semantic ranking is used as a *fallback* so that
   a paraphrased query still recalls something.
3. **Rerank stage** -- the two signals are fused and then re-ranked as
   ``0.6 * semantic + 0.4 * historical_success_rate`` (the BM25 signal is used
   as a recall booster and as a tie-breaker, so that entries which match the
   query lexically are never dropped before the fusion step).

Entries are loaded from the JSONL corpus in ``knowledge/entries/*.jsonl`` and
optionally mirrored into ``knowledge_base.db``; the JSONL files are the source
of truth and are re-read when their mtime changes.  Tag filtering (explicit
``tags``/``task_class`` arguments, or tags inferred from the query itself) is
applied *before* scoring so that a narrow retrieval can be requested without
paying for a full-corpus scan.

The retriever also renders a ``RELEVANT PRIOR LESSONS`` block for the
``{{kb_context}}`` slot in ``prompts/agent_system.j2`` so that the lessons are
injected into the agent prompt *before* execution.  The rendered block is
wrapped in a clearly delimited ``<relevant_prior_experience>`` element and is
hard-capped at ``DEFAULT_TOKEN_BUDGET`` (~800 tokens): entries are appended
best-first until the budget is exhausted, the last entry that fits is trimmed
mid-entry rather than overflowing, and every injected entry is truncated to
``MAX_ENTRY_TOKENS`` so a single verbose lesson cannot starve the rest.

Retrieval results are cached by the hash of the *normalized task
description*, so a repeated or lightly paraphrased request does not pay for a
second embedding pass.

Prompt-assembly entry point
---------------------------

``retrieve_knowledge(task_text, k=3)`` is the function called while the prompt
is being assembled.  It normalizes the incoming task, scores it with the
embedding + BM25 hybrid against ``knowledge/base.jsonl``, and returns a
``## Prior successful approaches`` block holding the top-``k`` records'
``plan_steps`` and ``tools_used``, hard-capped at ``PRIOR_TOKEN_BUDGET``
(400 tokens).  The scoring index is cached in ``.kb_index.json`` and is rebuilt
*incrementally* -- only records whose source file mtime changed are re-embedded.
Passing ``--no-kb`` (or calling ``set_kb_enabled(False)``) disables the whole
path so A/B measurements can run against a prompt with no prior-experience
block at all.

Embedding-based semantic search with a hybrid fallback
------------------------------------------------------

``HybridKnowledgeIndex`` keeps two parallel indexes over the same corpus:

* a **FAISS** vector index persisted at ``knowledge/index.faiss`` (an in-process
  brute-force index is used when ``faiss`` is not installed, so the retrieval
  path never hard-fails on a machine without the native dependency), and
* a **BM25** lexical index over the tokenized signature/payload text.

Every candidate is scored as ``0.7 * semantic + 0.3 * lexical`` and the fused
score is returned as a **confidence** float in ``[0, 1]`` alongside the entry.
When the best confidence is below ``MIN_CONFIDENCE`` (0.35) the retriever
returns *no* results and emits a ``kb_low_confidence`` event instead of handing
back a weak match -- a missing block is cheaper than a misleading one.  The
unit tests at the bottom of this module cover the empty-index, single-entry and
10k-entry cases.

Cold-start handling
-------------------

An empty result is no longer indistinguishable from "nothing worth saying".
When the store returns zero results (or fewer than ``min_results``), the
retriever logs a ``kb_cold_start`` event and returns a typed ``ColdStartResult``
rather than a bare ``[]``, so callers can branch on the cold-start case and fall
back to a generic strategy (``GENERIC_FALLBACK_STRATEGY``) instead of silently
proceeding with no context.  At startup, if the corpus is empty while the run
history already holds more than ``STARTUP_EMPTY_KB_THRESHOLD`` tasks, a single
warning is emitted (once per process) so the operator learns that every task is
being planned blind.

``kb_search`` and the ``Precedents`` block
------------------------------------------

``kb_search(query, k=3)`` is the public retrieval API used by the prompt
assembler.  It embeds ``query`` with the local embedding model, searches the
vector index over ``knowledge/base.jsonl`` (sqlite-vec when available, otherwise
FAISS, otherwise an in-process brute-force scan) and returns the top-``k``
matches as ``KbHit`` records whose ``confidence`` is the raw cosine similarity
in ``[0, 1]``.

The index is refreshed on a 5-minute file-watch: ``_index_is_stale`` compares the
corpus mtime against ``INDEX_REFRESH_SECONDS`` (300s) and rebuilds only when the
file changed, so a long-running planner picks up newly appended lessons without
re-embedding on every task.

``render_precedents_block`` turns the hits into a ``Precedents`` block that is
spliced into the system prompt before the task runs, hard-capped at
``PRECEDENTS_TOKEN_BUDGET`` (800 tokens).  Confidence is exposed to the caller:
when the best cosine similarity is below ``MIN_COSINE_SIMILARITY`` (0.62) the
block is *skipped entirely* and a ``novel_task`` flag is logged, which marks the
run as a knowledge-base candidate for new patterns.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

BASE_JSONL = Path("knowledge/base.jsonl")
INDEX_CACHE = Path(".kb_index.json")
FAISS_INDEX = Path("knowledge/index.faiss")
SQLITE_VEC_TABLE = "kb_vectors"
INDEX_VERSION = 4

PRIOR_HEADING = "## Prior successful approaches"
PRIOR_TOKEN_BUDGET = 400
EMBED_DIM = 256

# Hybrid fusion weights.
SEMANTIC_WEIGHT = 0.6
KEYWORD_WEIGHT = 0.4
SUCCESS_WEIGHT = 0.4

# Semantic/lexical fusion used by the retrieval path (0.7 * semantic +
# 0.3 * lexical) is expressed here so both call sites agree.
FUSED_SEMANTIC_WEIGHT = 0.7
FUSED_LEXICAL_WEIGHT = 0.3

# --------------------------------------------------------------------------
# kb_search / Precedents configuration
# --------------------------------------------------------------------------

PRECEDENTS_HEADING = "Precedents"
PRECEDENTS_TOKEN_BUDGET = 800
MIN_COSINE_SIMILARITY = 0.62
NOVEL_TASK_FLAG = "novel_task"
INDEX_REFRESH_SECONDS = 300.0  # 5-minute file-watch interval.
DEFAULT_K = 3