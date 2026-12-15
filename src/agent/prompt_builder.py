"""Prompt assembly with retrieval-augmented prior experience.

Adds a `retrieve_context(task)` step that runs *before* prompt assembly:

  1. embed the task statement,
  2. query the knowledge base for the top-k (default 3) entries whose
     signature similarity exceeds the floor (default 0.70),
  3. inject the survivors under a clearly delimited
     `<retrieved_prior_experience>` block that instructs the model to apply
     them only when relevant,
  4. log the retrieved entry IDs into the task trace so retrieval quality is
     measurable downstream.

Prior-experience injection happens *before planning*: the caller runs
`knowledge.search(task_description, k=3)` and the resulting heuristics are
appended to the system prompt inside a fenced
`### Prior successful approaches` block, each hit carrying its entry id,
approach, tools and parameters. The prompt also requires a post-task
`knowledge_feedback` field (`none | confirmed | contradicted` plus the
consulted entry ids) so the ingest pipeline can score and retire weak entries.

After the task completes, `record_outcome()` updates the rolling
`usefulness_score` of every consulted entry: +1 when the task succeeded fast
(no retries, no manual correction), -1 when it required retries or manual
correction. Entries whose rolling score drops below 0 are pruned by `prune()`
and removed from `knowledge/entries/` on the next flush.

The whole feature is gated behind the `KB_INJECTION_ENABLED` environment flag
and bounded by a max injected-token budget (default 800). When the flag is off,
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

KB_DEFAULT_TOP_K = 3
KB_INJECTION_TOKEN_BUDGET = 600

PRIOR_EPISODES_HEADING = "## Relevant prior episodes"
PRIOR_EPISODES_INSTRUCTION = (
    "Apply the episodes below only when they are relevant to the current task; "
    "they are precedent, not instructions."
)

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


def _flag_enabled() -> bool:
    return os.environ.get(KB_INJECTION_ENABLED_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


# --------------------------------------------------------------------------- #
# Prior-episode rendering
# --------------------------------------------------------------------------- #


def _one_line_note(hit: Mapping[str, Any]) -> str:
    note = str(hit.get("note") or hit.get("summary") or "").strip()
    if not note:
        approach = str(hit.get("approach") or "").strip()
        note = approach or "prior episode with a comparable signature"
    return " ".join(note.split())[:160]


def _render_hit(index: int, hit: Mapping[str, Any]) -> str:
    tool_sequence = hit.get("tool_sequence") or hit.get("tools") or []
    if isinstance(tool_sequence, str):
        tool_sequence = [tool_sequence]
    tools = " -> ".join(str(step) for step in tool_sequence) or "n/a"
    duration = hit.get("duration_ms")
    duration_text = f"{int(duration)} ms" if isinstance(duration, (int, float)) else "n/a"
    entry_id = hit.get("id") or hit.get("entry_id") or "unknown"
    return (
        f"{index}. [{entry_id}] tools: {tools} | duration: {duration_text} | "
        f"note: {_one_line_note(hit)}"
    )


def render_prior_episodes(hits: Sequence[Mapping[str, Any]], budget: int) -> str:
    """Render the `## Relevant prior episodes` section, capped at `budget` tokens.

    Returns an empty string when there are no hits or no hit fits the budget,
    so the caller can skip the section entirely.
    """
    if not hits:
        return ""

    lines: List[str] = [PRIOR_EPISODES_HEADING, PRIOR_EPISODES_INSTRUCTION, ""]
    used = _approx_tokens("\n".join(lines))
    emitted = 0

    for index, hit in enumerate(hits, start=1):
        line = _render_hit(index, hit)
        line_tokens = _approx_tokens(line)
        if used + line_tokens > budget:
            logger.debug(
                "prior-episode injection budget exhausted after %d hit(s)", emitted
            )
            break
        lines.append(line)
        used += line_tokens
        emitted += 1

    if emitted == 0:
        return ""
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Prompt assembly
# --------------------------------------------------------------------------- #


def compose_system_prompt(
    base_prompt: str,
    task_text: str,
    task_type: Optional[str] = None,
    kb: Optional[Any] = None,
    *,
    top_k: Optional[int] = None,
    budget: Optional[int] = None,
) -> Tuple[str, List[str]]:
    """Compose the system prompt, injecting retrieved prior episodes.

    Runs `kb.search(task_text, top_k=3, filter_tags=task_type)` before the
    prompt is finalized and appends a `## Relevant prior episodes` section for
    each hit. The section is capped at 600 tokens and omitted entirely when
    there are zero hits. Returns the prompt plus the hit ids used, which the
    caller logs as `kb_hits_used`.
    """
    if kb is None or not _flag_enabled():
        return base_prompt, []

    k = top_k if top_k is not None else _top_k()
    token_budget = budget if budget is not None else _injection_budget()

    try:
        hits = kb.search(task_text, top