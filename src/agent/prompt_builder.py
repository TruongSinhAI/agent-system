"""Prompt assembly with retrieval-augmented prior knowledge.

Retrieval runs *before* the system prompt is rendered:

  1. embed the incoming task description,
  2. query `knowledge/entries.jsonl` for entries whose `kind` is one of
     {rule, run_pattern} and rank every candidate by cosine similarity
     against that embedding,
  3. keep the top-3 entries whose similarity clears the confidence floor
     (default 0.75),
  4. inject the survivors under a delimited `## Prior Learnings` block,
     one entry per line, rendered as
     `<id> | <signature> :: <payload>`,
  5. cap the whole injected block at a token budget (default 400),
  6. skip injection entirely when the store is empty (the current state) so a
     cold start adds no prompt bloat, and log a `kb_miss` counter whenever the
     query returns no entry above the similarity floor, so retrieval gaps are
     measurable,
  7. log the injected entry ids onto the task trace as `kb_hits_used` so
     retrieval quality can be measured downstream; the same ids are stored on
     the task record so the post-task hook can increment `injected_count` and
     (when the reflection step marks an entry helpful) `helpful_count`.

Retrieval happens *before planning*: the caller embeds the task statement,
scores the entry corpus, and the resulting block is appended to the system
prompt.

After the task completes, `record_outcome()` updates the rolling
`usefulness_score` of every consulted entry: +1 when the task succeeded fast
(no retries, no manual correction), -1 when it required retries or manual
correction. Entries whose rolling score drops below 0 are pruned by `prune()`
and removed from `knowledge/entries.jsonl` on the next flush.

The whole feature is gated behind the `KB_INJECTION_ENABLED` environment flag
and bounded by a max injected-token budget (default 400). When the flag is off,
the knowledge base is empty/unreachable, or every candidate falls below the
similarity floor, the step degrades gracefully to a zero-context result: the
prompt is assembled exactly as it would have been without retrieval.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

KB_INJECTION_ENABLED_ENV = "KB_INJECTION_ENABLED"
KB_TOP_K_ENV = "KB_TOP_K"
KB_INJECTION_TOKEN_BUDGET_ENV = "KB_INJECTION_TOKEN_BUDGET"
KB_SIMILARITY_FLOOR_ENV = "KB_SIMILARITY_FLOOR"

KB_ENTRIES_PATH = "knowledge/entries.jsonl"

KB_DEFAULT_TOP_K = 3
KB_INJECTION_TOKEN_BUDGET = 400
KB_SIMILARITY_FLOOR = 0.75

KB_ELIGIBLE_KINDS = frozenset({"rule", "run_pattern"})

RELEVANT_HEADING = "RELEVANT PRIOR KNOWLEDGE"
PRIOR_LEARNINGS_HEADING = "## Prior Learnings"
PRECEDENT_HEADING = "## Precedent"
NO_PLAYBOOK_HEADING = (
    "## No prior playbook — this is a novel task; record the winning sequence "
    "on completion"
)
PRIOR_INSTRUCTION = (
    "The approaches below succeeded on comparable tasks; follow one only when "
    "it genuinely fits, otherwise ignore them."
)
PRIOR_DEVIATION_INSTRUCTION = "If you deviated from a prior approach, append a diff note."
PRECEDENT_DEVIATION_INSTRUCTION = (
    "Follow the precedent above only while its trigger conditions hold; "
    "deviate when they do not, and record why in the diff note."
)

KB_MISS_COUNTER = "kb_miss"
KB_HITS_FIELD = "kb_hits_used"
KB_TRACE_FIELD = "kb_trace"
KB_INJECTED_IDS_FIELD = "kb_injected_ids"
KB_INJECTED_COUNT_FIELD = "injected_count"
KB_HELPFUL_COUNT_FIELD = "helpful_count"

# --------------------------------------------------------------------------- #
# Token budgeting
# --------------------------------------------------------------------------- #


def _approx_tokens(text: str) -> int:
    """Cheap ~4-chars-per-token estimate; good enough for a budget guard."""
    return max(1, math.ceil(len(text) / 4))


def _injection_budget() -> int:
    raw = os.environ.get(KB_INJECTION_TOKEN_BUDGET_ENV, "")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return KB_INJECTION_TOKEN_BUDGET
    return value if value > 0 else KB_INJECTION_TOKEN_BUDGET


def _top_k() -> int:
    raw = os.environ.get(KB_TOP_K_ENV, "")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return KB_DEFAULT_TOP_K
    return value if value > 0 else KB_DEFAULT_TOP_K


def _similarity_floor() -> float:
    raw = os.environ.get(KB_SIMILARITY_FLOOR_ENV, "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return KB_SIMILARITY_FLOOR
    return value if 0.0 < value <= 1.0 else KB_SIMILARITY_FLOOR


def _flag_enabled() -> bool:
    return os.environ.get(KB_INJECTION_ENABLED_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }

# --------------------------------------------------------------------------- #
# Embedding + cosine similarity
# --------------------------------------------------------------------------- #


def _embed(text: str, kb: Optional[Any] = None) -> List[float]:
    """Embed `text`, preferring the knowledge base's own embedder.

    Falls back to a deterministic hashing embedding so retrieval still works
    (degraded, but non-crashing) when the kb exposes no embedder.
    """
    embedder = getattr(kb, "embed", None)
    if callable(embedder):
        try:
            vector = embedder(text)
            if vector:
                return [float(x) for x in vector]
        except Exception:  # pragma: no cover - defensive
            logger.debug("kb.embed failed; falling back to hashing embedder", exc_info=True)

    dims = 256
    vector = [0.0] * dims
    for token in text.lower().split():
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        index = int.from_bytes(d