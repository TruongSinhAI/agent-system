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
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

BASE_JSONL = Path("knowledge/base.jsonl")
INDEX_CACHE = Path(".kb_index.json")
FAISS_INDEX = Path("knowledge/index.faiss")
INDEX_VERSION = 3

PRIOR_HEADING = "## Prior successful approaches"
PRIOR_TOKEN_BUDGET = 400
EMBED_DIM = 256

# Hybrid fusion weights.
SEMANTIC_WEIGHT = 0.6
KEYWORD_WEIGHT = 0.4
SUCCESS_WEIGHT = 0.4

# Semantic/lexical fusion used by the retrieval path (0.7 *

# --------------------------------------------------------------------------
# Cold-start configuration
# --------------------------------------------------------------------------

MIN_RESULTS = 1
STARTUP_EMPTY_KB_THRESHOLD = 100

COLD_START_EVENT = "kb_cold_start"
LOW_CONFIDENCE_EVENT = "kb_low_confidence"

GENERIC_FALLBACK_STRATEGY = (
    "No prior lesson matched this task. Decompose it into the smallest "
    "verifiable steps, prefer the most standard tool for each step, and record "
    "the outcome so the next run is not blind."
)

# --------------------------------------------------------------------------
# Typed results
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ColdStartResult:
    """Returned in place of an empty result list.

    Carrying the reason as a type (rather than ``[]``) forces every caller to
    acknowledge that the prompt was assembled without prior experience.
    """

    query: str
    reason: str
    results: Tuple["KnowledgeEntry", ...] = ()
    fallback_strategy: str = GENERIC_FALLBACK_STRATEGY

    def __bool__(self) -> bool:
        return False

    @property
    def is_cold_start(self) -> bool:
        return True


@dataclass
class RetrievalOutcome:
    """Uniform envelope for every retrieval path.

    ``results`` is empty exactly when ``cold_start`` is true, so callers can
    treat the two as a single branch.
    """

    results: List["KnowledgeEntry"]
    scores: List[float]
    cold_start: bool = False
    reason: str = ""
    fallback_strategy: str = GENERIC_FALLBACK_STRATEGY

    @property
    def is_cold_start(self) -> bool:
        return self.cold_start

    def as_cold_start(self, query: str)