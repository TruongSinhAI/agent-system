```python
"""Context assembly for the agent prompt.

Retrieves the most relevant knowledge_base entries for the current task_type
and injects them into the system prompt as a 'Prior successful approaches'
section. Retrieval is capped at 500 tokens and skipped entirely when the
knowledge base is empty, so an empty store never inflates the prompt.
"""

from typing import Any, Dict, List, Optional, Sequence

MAX_APPROACHES_TOKENS = 500
MAX_APPROACHES = 3


def _estimate_tokens(text: str) -> int:
    """Rough token estimate (~4 chars/token) used for the section cap."""
    return max(0, len(text) // 4)


def _truncate_to_tokens(text: str, limit: int) -> str:
    if _estimate_tokens(text) <= limit:
        return text
    return text[: limit * 4].rstrip() + " ..."


def retrieve_knowledge_base_hits(
    knowledge_base: Sequence[Dict[str, Any]],
    task_type: str,
    limit: int = MAX_APPROACHES,
) -> List[Dict[str, Any]]:
    """Top-`limit` knowledge_base entries matching `task_type`.

    Ordered by recency (most recent first), then by confidence (highest first).
    """
    if not knowledge_base:
        return []

    matching = [e for e in knowledge_base if e.get("task_type") == task_type]
    matching.sort(
        key=lambda e: (
            e.get("created_at", "") or e.get("timestamp", "") or "",
            float(e.get("confidence", 0.0) or 0.0),
        ),
        reverse=True,
    )
    return matching[:limit]


def build_prior_approaches_section(hits: Sequence[Dict[str, Any]]) -> str:
    """Render retrieved entries as the 'Prior successful approaches' block."""
    if not hits:
        return ""

    lines = ["Prior successful approaches:"]
    for entry in hits:
        lines.append(
            "- {approach} (confidence: {confidence:.2f})".format(
                approach=entry.get("approach", "").strip(),
                confidence=float(entry.get("confidence", 0.0) or 0.0),
            )
        )

    return _truncate_to_tokens("\n".join(lines), MAX_APPROACHES_TOKENS)


def assemble_context(
    system_prompt: str,
    task_type: str,
    knowledge_base: Optional[Sequence[Dict[str, Any]]] = None,
    trace: Optional[Dict[str, Any]] = None,
) -> str:
    """Assemble the system prompt, injecting prior approaches when useful.

    `kb_hits` is recorded on the trace so retrieval effectiveness is measurable.
    """
    kb = knowledge_base or []
    hits = retrieve_knowledge_base_hits(kb, task_type)

    if trace is not None:
        trace["kb_hits"] = len(hits)

    # Skip injection entirely when the knowledge base is empty (or yields
    # nothing for this task_type) to avoid prompt bloat.
    if not kb or not hits:
        return system_prompt

    section = build_prior_approaches_section(hits)
    if not section:
        return system_prompt

    return f"{system_prompt.rstrip()}\n\n{section}"
```