"""Prompt assembly with retrieval-augmented prior experience.

Retrieval runs *before* the system prompt is rendered:

  1. embed the incoming task description,
  2. query `knowledge/entries.jsonl` and rank every candidate by cosine
     similarity against that embedding,
  3. keep the top-5 entries whose similarity clears the confidence floor
     (default 0.70) *and* whose `success_count` is at least 3,
  4. inject the survivors under a `PROVEN PATTERNS` header as one line per
     hit, rendered as
     `PROVEN PATTERNS: <tool_chain> (used N times, avg Xms, success rate Y%)`,
  5. cap the whole injected block at a token budget (default 400),
  6. when the knowledge base is empty — or nothing clears the floor — skip the
     block entirely so a cold start adds no prompt bloat,
  7. log the injected entry ids onto the task trace as `kb_hits_used` so
     retrieval quality can be measured downstream.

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

KB_DEFAULT_TOP_K = 5
KB_INJECTION_TOKEN_BUDGET = 400
KB_SIMILARITY_FLOOR = 0.70
KB_MIN_SUCCESS_COUNT = 3

PROVEN_HEADING = "PROVEN PATTERNS"
NO_PLAYBOOK_HEADING = (
    "## No prior playbook — this is a novel task; record the winning sequence "
    "on completion"
)
PRIOR_INSTRUCTION = (
    "The approaches below succeeded on comparable tasks; follow one only when "
    "it genuinely fits, otherwise ignore them."
)
PRIOR_DEVIATION_INSTRUCTION = "If you deviated from a prior approach, append a diff note."

KB_HITS_FIELD = "kb_hits_used"
KB_TRACE_FIELD = "kb_trace"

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

    digest = hashlib.sha256(text.encode("utf-8")).digest()
    vector = [(b / 127.5) - 1.0 for b in digest]
    # Widen to a usable dimensionality by re-hashing
    for _ in range(7):
        digest = hashlib.sha256(digest).digest()
        vector.extend((b / 127.5) - 1.0 for b in digest)
    return vector


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b:
        return 0.0
    n = min(len(a), len(b))
    dot = sum(a[i] * b[i] for i in range(n))
    na = math.sqrt(sum(a[i] * a[i] for i in range(n)))
    nb = math.sqrt(sum(b[i] * b[i] for i in range(n)))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


# --------------------------------------------------------------------------- #
# Retrieval
# --------------------------------------------------------------------------- #


@dataclass
class KbHit:
    entry_id: str
    tool_chain: str
    success_count: int
    avg_duration_ms: float
    success_rate: float
    similarity: float

    def render(self) -> str:
        return (
            f"{PROVEN_HEADING}: {self.tool_chain} "
            f"(used {self.success_count} times, "
            f"avg {int(round(self.avg_duration_ms))}ms, "
            f"success rate {self.success_rate:.0%})"
        )


@dataclass
class RetrievalResult:
    block: str
    hits: List[KbHit] = field(default_factory=list)

    @property
    def injected(self) -> bool:
        return bool(self.block)


def _entry_tool_chain(entry: Mapping[str, Any]) -> str:
    chain = entry.get("tool_chain") or entry.get("tools") or entry.get("strategy") or ""
    if isinstance(chain, (list, tuple)):
        return " -> ".join(str(step) for step in chain)
    return str(chain).strip()


def _entry_success_count(entry: Mapping[str, Any]) -> int:
    try:
        return int(entry.get("success_count", 0) or 0)
    except (TypeError, ValueError):
       