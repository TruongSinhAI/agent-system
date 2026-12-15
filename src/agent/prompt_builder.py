"""Prompt assembly with retrieval-augmented prior experience.

Adds a retrieval step that runs *before* the system prompt is rendered:

  1. embed the current task description,
  2. query `knowledge/entries` and rank every candidate by cosine similarity
     against that embedding,
  3. keep the top-k (default 3) entries whose similarity exceeds the floor
     (default 0.70),
  4. inject the survivors as a compact `KNOWN PLAYBOOKS` block, one line per
     hit, formatted as
     `- KNOWN PLAYBOOKS: <trigger> -> <steps> (avg <latency>ms, <tokens>tok,
       used <n>x)`,
  5. cap the whole block at a token budget (default 600),
  6. append the post-run instruction "If you deviated from a playbook, append
     a diff note." so deviations are captured for later scoring,
  7. persist the retrieved entry ids onto the task trace as `kb_hits_used` so
     retrieval precision can be measured downstream.

Retrieval happens *before planning*: the caller embeds the task statement,
scores the entry corpus, and the resulting playbooks are appended to the
system prompt. Each injected line carries the entry's trigger, its step
summary, the rolling average latency, the average token cost and the
application count.

After the task completes, `record_outcome()` updates the rolling
`usefulness_score` of every consulted entry: +1 when the task succeeded fast
(no retries, no manual correction), -1 when it required retries or manual
correction. Entries whose rolling score drops below 0 are pruned by `prune()`
and removed from `knowledge/entries/` on the next flush.

The whole feature is gated behind the `KB_INJECTION_ENABLED` environment flag
and bounded by a max injected-token budget (default 600). When the flag is off,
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

KB_DEFAULT_TOP_K = 3
KB_INJECTION_TOKEN_BUDGET = 600
KB_SIMILARITY_FLOOR = 0.70

PLAYBOOK_HEADING = "KNOWN PLAYBOOKS"
PLAYBOOK_INSTRUCTION = (
    "The playbooks below have been proven on comparable tasks; follow one only "
    "when it genuinely fits, otherwise ignore them."
)
PLAYBOOK_DEVIATION_INSTRUCTION = "If you deviated from a playbook, append a diff note."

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
    vector = [ (b / 127.5) - 1.0 for b in digest ]
    # Widen to a usable dimensionality by re-hashing.
    while len(vector) < 64:
        digest = hashlib.sha256(digest).digest()
        vector.extend([ (b / 127.5) - 1.0 for b in digest ])
    return vector


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


# --------------------------------------------------------------------------- #
# Playbook rendering
# --------------------------------------------------------------------------- #


def _entry_id(hit: Mapping[str, Any]) -> str:
    return str(hit.get("id") or hit.get("entry_id") or "unknown")


def _trigger_text(hit: Mapping[str, Any]) -> str:
    text = str(
        hit.get("trigger")
        or hit.get("condition")
        or hit.get("when")
        or hit.get("pattern")
        or ""
    ).strip()
    if not text:
        text = "comparable task signature"
    return " ".join(text.split())[:80]


def _steps_text(hit: Mapping[str, Any]) -> str:
    steps = hit.get("steps") or hit.get("approach") or hit.get("note") or ""
    if isinstance(steps, (list, tuple)):
        text = " -> ".join(str(step).strip() for step in steps if str(step).strip())
    else:
        text = " ".join(str(steps).split())
    if not text:
        text = "reuse