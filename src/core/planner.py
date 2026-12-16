```python
"""Retrieval-augmented planning.

Before the planner runs, the task description is embedded and queried against
the knowledge base for the top-3 entries whose `trigger_pattern` best matches.
Those entries are injected into the planner prompt as a "Prior successful
approaches" block, capped at ~400 tokens. The retrieved entry IDs are recorded
on the run record so promotion logic can attribute outcomes back to specific
entries. When the KB is empty (or unavailable), planning falls back silently
to the un-augmented prompt.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Iterable, Protocol, Sequence

logger = logging.getLogger(__name__)

TOP_K = 3
MAX_PRIOR_TOKENS = 400
_TOKENS_PER_CHAR = 4.0  # rough estimate; ~4 chars per token


class Embedder(Protocol):
    def embed(self, text: str) -> list[float]: ...


class KnowledgeBase(Protocol):
    def entries(self) -> Iterable["KBEntry"]: ...


@dataclass(frozen=True)
class KBEntry:
    entry_id: str
    trigger_pattern: str
    approach: str


@dataclass
class RunRecord:
    run_id: str
    task_description: str
    retrieved_entry_ids: list[str] = field(default_factory=list)
    prior_block_tokens: int = 0
    planner_prompt: str = ""


# ---------------------------------------------------------------- retrieval


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def retrieve_prior_approaches(
    task_description: str,
    embedder: Embedder,
    kb: KnowledgeBase,
    top_k: int = TOP_K,
) -> tuple[list[KBEntry], float]:
    """Return the top-`top_k` KB entries by similarity of trigger_pattern.

    Returns an empty list when the KB is empty; callers fall back silently.
    """
    query_vec = embedder.embed(task_description)
    scored = [
        (_cosine(query_vec, embedder.embed(e.trigger_pattern)), e)
        for e in kb.entries()
    ]
    scored = [(s, e) for s, e in scored if s > 0.0]
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [e for _, e in scored[:top_k]], scored[0][0] if scored else 0.0


# ------------------------------------------------------------- prompt build


def _estimate_tokens(text: str) -> int:
    return int(len(text) / _TOKENS_PER_CHAR) + 1


def _truncate_to_tokens(text: str, max_tokens: int) -> str:
    budget = max(0, max_tokens) * _TOKENS_PER_CHAR
    if len(text) <= budget:
        return text
    return text[: int(budget)].rstrip() + " ..."


def build_prior_block(entries: Sequence[KBEntry]) -> str:
    if not entries:
        return ""
    lines = ["Prior successful approaches:"]
    for i, e in enumerate(entries, start=1):
        lines.append(f"{i}. [{e.entry_id}] {e.approach.strip()}")
    return "\n".join(lines)


def build_planner_prompt(
    task_description: str,
    prior_block: str = "",
    max_prior_tokens: int = MAX_PRIOR_TOKENS,
) -> str:
    base = f"Plan the following task.\n\nTask: {task_description}\n"
    if not prior_block:
        return base
    prior_block = _truncate_to_tokens(prior_block, max_prior_tokens)
    return f"{base}\n{prior_block}\n"


# ------------------------------------------------------------------ driver


def plan_with_retrieval(
    run_record: RunRecord,
    embedder: Embedder,
    kb: KnowledgeBase,
) -> str:
    """Augment the planner prompt with retrieved KB entries, if any."""
    entries, _ = retrieve_prior_approaches(run_record.task_description, embedder, kb)

    if not entries:
        # KB empty or no match: fall back silently to the current prompt.
        run_record.planner_prompt = build_planner_prompt(run_record.task_description)
        return run_record.planner_prompt

    prior_block = build_prior_block(entries)
    run_record.prior_block_tokens = _estimate_tokens(prior_block)
    run_record.retrieved_entry_ids = [e.entry_id for e in entries]
    run_record.planner_prompt = build_planner_prompt(
        run_record.task_description, prior_block
    )
    logger.debug(
        "retrieved %d KB entries for run %s: %s",
        len(entries),
        run_record.run_id,
        run_record.retrieved_entry_ids,
    )
    return run_record.planner_prompt
```