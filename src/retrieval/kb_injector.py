"""Knowledge-retrieval injection layer.

Before each task is dispatched the task prompt is embedded and the KB is
queried for the ``kb.retrieval.top_k`` (k=3) nearest knowledge entries by
cosine similarity over cached task embeddings.  Entries whose cosine
similarity falls below the configured threshold (0.72) are discarded, as are
any entries whose ``status`` is not ``active`` (archived entries are never
deleted, they are simply excluded from retrieval).  Surviving entries are
rendered as a ``RELEVANT PRIOR KNOWLEDGE`` block -- carrying the approach,
the ``tool_sequence`` and the plan's measured metrics (``avg_latency``,
``avg_tokens``, ``usage_count`` and ``win_rate``) -- and injected into the
system prompt, truncated to fit ``kb.retrieval.max_tokens``.

Every task logs ``kb_hits`` (number of entries injected), ``kb_top_score``
(highest cosine similarity returned) and ``kb_used`` (the uids of the
injected entries) into its trace record, so entry-level effectiveness
(``usage_count`` / ``win_rate``) can be measured per entry after the fact.

A weekly job re-scores every entry on its actual reuse-to-outcome ratio and
auto-archives entries whose ``usage_count >= 5`` and whose ``win_rate < 0.4``
(archived entries are never deleted, they are simply excluded from
retrieval).

``kb stats`` prints a per-entry table of usage count and win rate.

Embeddings are cached in ``knowledge/index.faiss`` and the index is refreshed
incrementally as new JSONL records appear.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import tempfile
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

try:  # optional, only used for exact token accounting
    import tiktoken  # type: ignore
except Exception:  # pragma: no cover - tiktoken is optional
    tiktoken = None  # type: ignore

try:
    import faiss  # type: ignore
    import numpy as np
except Exception:  # pragma: no cover - hard dependency at runtime
    faiss = None  # type: ignore
    np = None  # type: ignore

log = logging.getLogger(__name__)

#: Heading of the block injected into the system prompt.
PRIOR_KNOWLEDGE_HEADING = "RELEVANT PRIOR KNOWLEDGE"

#: Statuses an entry may carry.  Only ``active`` entries are retrievable.
STATUS_ACTIVE = "active"
STATUS_ARCHIVE = "archive"

#: Auto-archive rule: an entry used at least this many times ...
AUTO_ARCHIVE_MIN_USES = 5
#: ... and winning less often than this is demoted to ``archive``.
AUTO_ARCHIVE_MAX_WIN_RATE = 0.4

#: Trace file appended to with one record per task carrying the injected uids.
TRACE_PATH = Path("traces/tasks.jsonl")


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------


@dataclass
class RetrievalConfig:
    """Subset of config governing the knowledge-retrieval injection layer.

    Mirrors the ``kb.retrieval`` section::

        kb:
          retrieval:
            enabled: true
            max_tokens: 400
            top_k: 3
            similarity_threshold: 0.72
            index_path: knowledge/index.faiss
            corpus_path: knowledge/approaches.jsonl
            trace_path: traces/tasks.jsonl
    """

    enabled: bool = True
    max_tokens: int = 400
    top_k: int =