```python
"""Context assembly for the agent prompt.

Retrieves the top-3 knowledge_base entries most relevant to the current task
description and injects them into the system prompt as a '## Prior Art' block
(pattern, proven tool sequence, cost, success count). Retrieval is capped at
500 tokens and skipped entirely when the knowledge base is empty, so an empty
store never inflates the prompt.
"""

from typing import Any, Dict, List, Optional, Sequence

MAX_PRIOR_ART_TOKENS = 500
MAX_PRIOR_ART = 3


def _estimate_tokens(text: str) -> int:
    """Rough token estimate (~4 chars/token) used for the section cap."""
    return max(0, len(text) // 4)


def _truncate_to_tokens(text: str, limit: int) -> str:
    if _estimate_tokens(text) <= limit:
        return text
    return text[: limit * 4].rstrip() + " ..."


def _query_terms(task_description: str) -> List[str]:
    """Tokenise the task description into the retrieval query terms."""
    return [t for t in task_description.lower().split() if len(t) > 2]


def retrieve_prior_art(
    knowledge_base: Any,
    task_description: str,
    limit: int = MAX_PRIOR_ART,
) -> List[Dict[str, Any]]:
    """Run a retrieval query on `task_description` and return the top-`limit` hits.

    Entries are scored by overlap between the query terms and the entry's
    pattern/task_type text, then ordered by recency and confidence.
    """
    if knowledge_base is None or knowledge_base.is_empty():
        return []

    query = _query_terms(task_description)
    scored: List[Any] = []
    for entry in knowledge_base.all():
        haystack = "{pattern} {task_type}".format(
            pattern=entry.get("pattern", ""),
            task_type=entry.get("task_type", ""),
        ).lower()
        score = sum(1 for term in query if term in haystack)
        if score <= 0:
            continue
        scored.append(
            (
                score,
                entry.get("created_at", "") or entry.get("timestamp", "") or "",
                float(entry.get("confidence", 0.0) or 0.0),
                entry,
            )
        )

    scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return [item[3] for item in scored[:limit]]


def build_prior_art_section(hits: Sequence[Dict[str, Any]]) -> str:
    """Render retrieved entries as the '## Prior Art' block."""
    if not hits:
        return ""

    lines = ["## Prior Art"]
    for entry in hits:
        tool_sequence = " -> ".join(entry.get("tool_sequence", []) or []) or "(none)"
        lines.append(
            "- pattern: {pattern}\n"
            "  proven tool sequence: {tool_sequence}\n"
            "  cost: {cost}\n"
            "  success count: {success_count}".format(
                pattern=entry.get("pattern", "").strip(),
                tool_sequence=tool_sequence,
                cost=entry.get("cost", 0),
                success_count=entry.get("success_count", 0),
            )
        )

    lines.append(
        "Rule: if a retrieved entry's tool_sequence differs from the plan you "
        "chose, you must state why you deviated from it."
    )

    return _truncate_to_tokens("\n".join(lines), MAX_PRIOR_ART_TOKENS)


def assemble_context(
    system_prompt: str,
    task_description: str,
    knowledge_base: Optional[Any] = None,
    trace: Optional[Dict[str, Any]] = None,
) -> str:
    """Assemble the system prompt, injecting prior art when useful.

    `kb_hits` is recorded on the trace so retrieval effectiveness is measurable.
    """
    kb = knowledge_base

    # Skip the retrieval query entirely when the knowledge base is empty so the
    # empty-KB state today causes no overhead.
    if kb is None or kb.is_empty():
        if trace is not None:
            trace["kb_hits"] = 0
        return system_prompt

    hits = retrieve_prior_art(kb, task_description, limit=MAX_PRIOR_ART)

    if trace is not None:
        trace["kb_hits"] = len(hits)

    if not hits:
        return system_prompt

    section = build_prior_art_section(hits)
    if not section:
        return system_prompt

    return f"{system_prompt.rstrip()}\n\n{section}"
```