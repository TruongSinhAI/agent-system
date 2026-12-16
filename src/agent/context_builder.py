```python
"""Context assembly for the agent prompt.

Retrieves the top-3 knowledge_base entries most relevant to the task description
via ``kb.search(query, k=3, min_score=0.72)`` and injects them into the system
prompt under a '## Prior successful approaches' block (pattern_signature,
canonical_step_sequence, avg_duration_ms). The injected entries are recorded on
the trace so the distiller can score entry utility (injected_and_succeeded vs
injected_but_degraded). Injection is skipped entirely when ``kb.count == 0``, so
an empty store never inflates the prompt.
"""

from typing import Any, Dict, List, Optional, Sequence

MAX_PRIOR_ART_TOKENS = 500
MAX_PRIOR_ART = 3
MIN_SCORE = 0.72


def _estimate_tokens(text: str) -> int:
    """Rough token estimate (~4 chars/token) used for the section cap."""
    return max(0, len(text) // 4)


def _truncate_to_tokens(text: str, limit: int) -> str:
    if _estimate_tokens(text) <= limit:
        return text
    return text[: limit * 4].rstrip() + " ..."


def _query_terms(task_description: str) -> str:
    """Build the retrieval query string from the task description."""
    return " ".join(t for t in task_description.lower().split() if len(t) > 2)


def retrieve_prior_art(
    knowledge_base: Any,
    task_description: str,
    k: int = MAX_PRIOR_ART,
    min_score: float = MIN_SCORE,
) -> List[Dict[str, Any]]:
    """Run ``kb.search`` on the task description and return the top-`k` matches.

    Matches below `min_score` are dropped by the store; the returned entries
    carry the fields rendered by :func:`build_prior_art_section`.
    """
    if knowledge_base is None or knowledge_base.count == 0:
        return []

    return list(
        knowledge_base.search(_query_terms(task_description), k=k, min_score=min_score)
    )


def build_prior_art_section(hits: Sequence[Dict[str, Any]]) -> str:
    """Render retrieved entries as the '## Prior successful approaches' block."""
    if not hits:
        return ""

    lines = ["## Prior successful approaches"]
    for entry in hits:
        step_sequence = (
            " -> ".join(entry.get("canonical_step_sequence", []) or []) or "(none)"
        )
        lines.append(
            "- pattern_signature: {pattern_signature}\n"
            "  canonical_step_sequence: {step_sequence}\n"
            "  avg_duration_ms: {avg_duration_ms}".format(
                pattern_signature=str(entry.get("pattern_signature", "")).strip(),
                step_sequence=step_sequence,
                avg_duration_ms=entry.get("avg_duration_ms", 0),
            )
        )

    lines.append(
        "Rule: if a retrieved entry's canonical_step_sequence differs from the "
        "plan you chose, you must state why you deviated from it."
    )

    return _truncate_to_tokens("\n".join(lines), MAX_PRIOR_ART_TOKENS)


def assemble_context(
    system_prompt: str,
    task_description: str,
    knowledge_base: Optional[Any] = None,
    trace: Optional[Dict[str, Any]] = None,
) -> str:
    """Assemble the system prompt, injecting prior art when useful.

    The injected entries are logged on the trace as ``kb_hits`` (count) and
    ``injected_entries`` (pattern signatures) so the distiller can score entry
    utility as injected_and_succeeded or injected_but_degraded.
    """
    kb = knowledge_base

    # Skip the retrieval query entirely when the knowledge base is empty so the
    # empty-KB state causes no prompt overhead.
    if kb is None or kb.count == 0:
        if trace is not None:
            trace["kb_hits"] = 0
            trace["injected_entries"] = []
        return system_prompt

    hits = retrieve_prior_art(kb, task_description, k=MAX_PRIOR_ART, min_score=MIN_SCORE)

    injected = [str(entry.get("pattern_signature", "")).strip() for entry in hits]

    if trace is not None:
        trace["kb_hits"] = len(hits)
        trace["injected_entries"] = injected

    if not hits:
        return system_prompt

    section = build_prior_art_section(hits)
    if not section:
        return system_prompt

    return f"{system_prompt.rstrip()}\n\n{section}"
```