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
INDEX_VERSION = 3

PRIOR_HEADING = "## Prior successful approaches"
PRIOR_TOKEN_BUDGET = 400
EMBED_DIM = 256

# Hybrid fusion weights.
SEMANTIC_WEIGHT = 0.6
KEYWORD_WEIGHT = 0.4
SUCCESS_WEIGHT = 0.4

_KB_ENABLED = True


def set_kb_enabled(enabled: bool) -> None:
    """Toggle the knowledge-base path (backing for the ``--no-kb`` flag)."""
    global _KB_ENABLED
    _KB_ENABLED = bool(enabled)


def kb_enabled() -> bool:
    return _KB_ENABLED


# --------------------------------------------------------------------------
# Normalization / tokenization
# --------------------------------------------------------------------------

_NON_WORD = re.compile(r"[^a-z0-9]+")
_STOPWORDS = frozenset(
    """a an the and or but if then than that this these those for from with
    without into onto over under of to in on at by as is are was were be been
    being do does did doing i it its my we you your they them us our please
    make using use used""".split()