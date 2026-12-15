## Relevant Prior Experience

<!--
  Retrieval-augmented context block.
  Assembled at prompt-build time; may be omitted entirely (see guards below).
-->

The following entries were retrieved from the prior-experience knowledge base as
potentially relevant to this task. They are *advisory*, not authoritative.

{kb_search(task_intent, top_k=5)}

Format for each rendered entry:

```
[K{n}] score={similarity:.3f} | {entry.title}
{entry.excerpt}
```

### How to use this block

- **Cite your sources.** When any retrieved entry influenced your approach, name it
  inline using its key (e.g. "Following [K2], I reused the existing retry wrapper…").
  Every entry you actually relied on must be cited at least once.
- **Do not cite entries you did not use.** Silence about an entry is expected and fine.
- **Flag conflicts explicitly.** If prior experience contradicts the current task's
  stated requirements, constraints, or observed behavior, add a line of the form:

  `> Conflict: [K{n}] recommends {X}, but this task requires {Y} because {reason}. I am following the current task.`

  State the conflict even when you are confident the current task should win. If *all*
  retrieved entries conflict, say so plainly rather than silently ignoring the block.
- **Never fabricate a citation.** If nothing in the block informed your approach, omit
  citations rather than inventing a loose connection.

### Assembly guards (token budget and graceful degradation)

Render the block only if all guards pass; otherwise emit **nothing at all** — not the
header, not a placeholder, not an empty section — so the prompt degrades to the
pre-retrieval behavior with no structural difference.

```python
KB_TOKEN_BUDGET = 800          # target ceiling for the rendered block
KB_SIM_THRESHOLD = 0.72        # minimum similarity to be considered relevant
KB_TOP_K = 5

def render_prior_experience(task_intent: str) -> str:
    # Guard 1: empty knowledge base
    if kb.is_empty():
        return ""

    hits = kb.search(task_intent, top_k=KB_TOP_K)

    # Guard 2: nothing cleared the similarity threshold
    hits = [h for h in hits if h.score >= KB_SIM_THRESHOLD]
    if not hits:
        return ""

    # Guard 3: token budget — keep highest-scoring hits that fit
    lines, used = [], 0
    for h in hits:
        excerpt = truncate_to_tokens(h.excerpt, KB_TOKEN_BUDGET - used)
        entry = f"[K{len(lines) + 1}] score={h.score:.3f} | {h.title}\n{excerpt}"
        cost = count_tokens(entry)
        if used + cost > KB_TOKEN_BUDGET:
            break
        lines.append(entry)
        used += cost

    if not lines:                       # Guard 4: budget too small for any entry
        return ""

    body = "\n\n".join(lines)
    return (
        "## Relevant Prior Experience\n\n"
        f"{body}\n\n"
        "Cite which retrieved entry (e.g. [K1]) informed your approach, and explicitly "
        "state when prior experience conflicts with the current task."
    )
```

Notes on the guards:

- **Budget accounting** includes the instruction text, so the ~800-token ceiling covers
  the whole block rather than just the excerpts.
- **Relevance threshold** is applied before budgeting, so a single high-scoring entry
  survives while a cluster of marginal ones is dropped wholesale.
- **Partial fit is allowed.** If only three of five hits fit, render three. If none fit,
  return the empty string.
- **Skip is silent.** Downstream code must not substitute `"(none)"` or similar; the
  absence of the section is the signal that retrieval contributed nothing.