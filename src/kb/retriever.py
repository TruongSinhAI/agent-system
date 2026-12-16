"""Precedent retrieval for the planner.

Embeds an incoming task description + tool-set signature, compares it against
the resolved cases stored in ``knowledge/base.jsonl`` using cosine similarity,
and injects the top-k resolved step sequences into the planner prompt as a
"Prior successful approaches" block.

A confidence score (mean similarity of the retrieved precedents) is computed
and precedents are only injected when confidence > ``CONFIDENCE_THRESHOLD``
(0.72) so that weak / noisy matches never reach the planner.

On top of the embedding path this module exposes ``retrieve(query, k=3)``, a
ranked search over the knowledge base that scores every entry by

  (a) exact ``task_type`` match,
  (b) token overlap against ``input_signature``,
  (c) recency decay with a 30-day half-life,
  (d) the stored ``confidence`` weight of the entry.

``retrieve`` is reachable from the command line as::

    kb search "<query>" [--k 3] [--json]

and every hit carries ``source_task_id`` so provenance is traceable.  The same
function is wired into :class:`TaskDispatcher`, which runs retrieval *before*
planning and injects the top hits as context.

Finally, :func:`build_prior_context` / :class:`RetrievalIntoPrompt` implement
the retrieval-into-prompt path: before a task executes, the top-3 semantically
similar records are rendered as a "Prior similar tasks" block capped at
``MAX_CONTEXT_TOKENS`` (800 tokens), and the run is logged with
``retrieval_hit_rate`` plus the retry / token-cost delta attributable to the
injected context.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

KNOWLEDGE_BASE_PATH = os.environ.get(
    "PRECEDENT_KB_PATH", os.path.join("knowledge", "base.jsonl")
)
CONFIDENCE_THRESHOLD = 0.72
DEFAULT_K = 3
EMBEDDING_DIM = 512

# --------------------------------------------------------------------------- #
# Ranking knobs for retrieve()
# --------------------------------------------------------------------------- #
RECENCY_HALF_LIFE_DAYS = 30.0

WEIGHT_TASK_TYPE = 0.35
WEIGHT_OVERLAP = 0.30
WEIGHT_RECENCY = 0.15
WEIGHT_CONFIDENCE = 0.20

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")
_STOPWORDS = frozenset(
    {
        "the", "a", "an", "and", "or", "to", "of", "for", "with", "on", "in",
        "is", "are", "be", "as", "at", "by", "from", "it", "this", "that",
    }
)

# --------------------------------------------------------------------------- #
# Retrieval-into-prompt knobs
# --------------------------------------------------------------------------- #
MAX_CONTEXT_TOKENS = 800
PRIOR_CONTEXT_HEADER = "Prior similar tasks"
RETRIEVAL_METRICS_PATH = os.environ.get(
    "PRECEDENT_RETRIEVAL_METRICS", os.path.join("knowledge", "retrieval_metrics.jsonl")
)


# --------------------------------------------------------------------------- #
# Embedding
# --------------------------------------------------------------------------- #
def _tokenize(text: str) -> List[str]:
    return [t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOPWORDS]


def embed(text: str) -> List[float]:
    """Deterministic hashed bag-of-words embedding (no external deps).

    Swap this out for a real encoder by replacing the body; the retriever only
    relies on cosine similarity between vectors of equal length.
    """
    vec = [0.0] * EMBEDDING_DIM
    tokens = _tokenize(text)
    if not tokens:
        return vec
    for i, tok in enumerate(tokens):
        h = hash(tok)
        idx = h % EMBEDDING_DIM
        sign = 1.0 if (h >> 16) % 2 == 0 else -1.0
        vec[idx] += sign * (1.0 / math.sqrt(i + 1))
    return _l2_normalize(vec)


def _l2_normalize(vec: Sequence[float]) -> List[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        return list(vec)
    return [v / norm for v in vec]


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


# --------------------------------------------------------------------------- #
# Task signature
# --------------------------------------------------------------------------- #
@dataclass
class TaskSignature:
    """Everything we embed for a candidate task."""

    description: str
    tools: Sequence[str] = field(default_factory=list)
    domain: str = ""

    def to_text(self) -> str:
        parts = [self.description.strip()]
        if self.tools:
            parts.append("tools: " + ", ".join(sorted(self.tools)))
        if self.domain:
            parts.append("domain: " + self.domain.strip())
        return "\n".join(p for p in parts if p)


# --------------------------------------------------------------------------- #
# Retrieval-into-prompt
# --------------------------------------------------------------------------- #
def _approx_tokens(text: str) -> int:
    """Cheap token proxy: whitespace words.  Good enough for a hard cap."""
    return len(text.split()) if text.strip() else 0


def _truncate_to_tokens(text: str, max_tokens: int) -> Tuple[str, bool]:
    words = text.split()
    if len(words) <= max_tokens:
        return text, False
    return