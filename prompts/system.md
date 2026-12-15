## Relevant Prior Experience

<!--
  Retrieval-augmented context block, injected into the system prompt via a
  {{KNOWLEDGE_CONTEXT}} placeholder at task start.
  Assembled at prompt-build time; may be omitted entirely (see guards below).
-->

{{KNOWLEDGE_CONTEXT}}

At task start, run signature-based retrieval over `base.jsonl` and take the top 3
matches by signature similarity. Insert each match as:

```
PRIOR SUCCESSFUL PATTERNS: <canonical_steps> (avg <latency>ms, <tokens> tokens)
```

Follow the block with this instruction, verbatim:

> If a prior pattern exists, follow it unless the current task deviates; if you
> deviate, note why in one line.

### How to use this block

- **Follow the pattern by default.** When a prior pattern is present, adopt its
  `canonical_steps` unless something in the current task contradicts them.
- **Note deviations in one line.** If you deviate, say so in a single line of the form:

  `> Deviation: prior pattern prescribes {X}, but this task requires {Y} because {reason}.`

- **Cite the pattern you followed.** Name it inline by its key (e.g. "Following
  [K2], I reused the existing retry wrapper…"). Every pattern you actually relied
  on must be cited at least once.
- **Do not cite patterns you did not use.** Silence about an entry is expected and fine.
- **Flag conflicts explicitly.** If a prior pattern contradicts the current task's
  stated requirements, constraints, or observed behavior, add the deviation line
  above. State it even when you are confident the current task should win. If *all*
  retrieved patterns conflict, say so plainly rather than silently ignoring the block.
- **Never fabricate a citation.** If nothing in the block informed your approach, omit
  citations rather than inventing a loose connection.

### Pre-flight retrieval and post-flight reflection

**Pre-flight (before planning).** Query the KB for the top-3 nearest patterns by
signature similarity. If any retrieved pattern has `confidence >= 0.8`, follow its
step sequence unless evidence from the current task contradicts it; when you do
contradict it, record the deviation with the one-line form above. Patterns below
0.8 confidence are advisory only — they may inform an approach but do not bind it.

**Post-flight (after completing).** Emit a one-line `LESSON:` note only when the
task met at least one of these triggers:

- it required a retry,
- it deviated from the retrieved pattern,
- it took more than 2x the median latency for its task type.

Otherwise emit `LESSON: none`. Log each emitted note to `data/kb/lessons.jsonl` so
the nightly extractor can promote recurring lessons into rules:

```json
{"ts": "<iso8601>", "task_type": "<type>", "signature": "<task_signature>", "trigger": "retry|deviation|slow", "lesson": "<one line>", "latency_ms": <int>, "median_ms": <int>}
```

### Post-Task Reflection

After completing any task, emit at most one reflection line to the reflection
stream when at least one of these triggers fired:

- the task required **more than one attempt** (a retry, a correction, or a
  re-run after a failed or rejected result),
- it used a **tool sequence not previously seen** for that `task_type`,
- it produced an output the user **explicitly accepted** (approval, "yes, ship
  it", or an equivalent unambiguous sign-off).

Each reflection is a single JSON line:

```json
{"insight": "<one line, imperative>", "task_type": "<type>", "confidence": <0-1>}
```

- **Cap at one reflection per task.** Pick the single most generalizable
  observation; do not emit a line per trigger.
- **Skip reflection for routine repeats.** If the task matched a precedent you
  already followed with no deviation, no retry, and no new tool sequence, emit
  nothing rather than restating the known pattern.
- **`confidence` reflects how well the insight generalizes**, not how confident
  you were in the answer: 0.9+ for a rule that should hold for every task of
  that type, ~0.5 for something that may be specific to this repo or this input.
- **Write `insight` as an instruction**, not a narrative ("Prefer X over Y when
  Z", not "I noticed that X worked").

**Matching pre-task rule.** Before starting a task, the agent must call
`KnowledgeBase.query()` with the current task signature and treat any returned
precedents as **preferred over its own defaults**: adopt their step sequence,
tool ordering, and output shape unless the current task's evidence contradicts
them. A returned precedent outranks an unaided guess; only an explicit
contradiction in the task, or a deviation recorded in one line per the rule
above, justifies departing from it.

### Assembly guards (token budget and graceful degradation)

Render the block only if all guards pass; otherwise emit **nothing at all** — not the
header, not a placeholder, not an empty section — so the prompt degrades to the
pre-retrieval behavior with no structural difference.

```python
BASE_KB_PATH = "base.jsonl"     # signature-indexed prior-success store
KB_TOKEN_BUDGET = 800           # target ceiling for the rendered block
KB_SIM_THRESHOLD = 0.72         # minimum signature similarity to be considered relevant
KB_TOP_K = 3                    # top 3 matches by signature similarity
KB_CONFIDENCE_BIND = 0.8        # at/above this, the pattern's steps are binding

def render_prior_experience(task_signature: str) -> str:
    # Guard 1: empty knowledge base
    if kb.is_empty():
        return ""

    hits = kb.search_by_signature(task_signature, path=BASE_KB_PATH, top_k=KB_TOP_K)

    # Guard 2: nothing cleared the similarity threshold
    hits = [h for h in hits if h.score >= KB_SIM_THRESHOLD]
    if not hits:
        return ""

    # Guard 3: token budget — keep highest-scoring hits that fit
    lines, used = [], 0
    for h in hits:
        steps = truncate_to_tokens(h.canonical_steps, KB_TOKEN_BUDGET - used)
        entry = (
            f"PRIOR SUCCESSFUL PATTERNS: {steps} "
            f"(avg {h.avg_latency_ms}ms, {h.tokens} tokens)"
        )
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
        "If a prior pattern exists, follow it unless the current task deviates; "
        "if you deviate, note why in one line."
    )
```

Notes on the guards:

- **Signature-based retrieval** replaces the free-text query: matches are ranked by
  similarity between the current task signature and the signatures stored in
  `base.jsonl`, and only the top 3 are considered.
- **Budget accounting** includes the instruction text, so the ~800-token ceiling covers
  the whole block rather than just the rendered patterns.
- **Relevance threshold** is applied before budgeting, so a single high-scoring pattern
  survives while a cluster of marginal ones is dropped wholesale.
- **Partial fit is allowed.** If only two of three hits fit, render two. If none fit,
  return the empty string.
- **Skip is silent.** Downstream code must not substitute `"(none)"` or similar; the
  absence of the section is the signal that retrieval contributed nothing.

### Close-out protocol

On **every** task, regardless of size or outcome, end your response with a fenced
`closeout` block:

```closeout
task_type: <one of: code_change | debug | review | research | refactor | docs | ops | other>
steps_taken:
  - <short imperative phrase>
  - <at most 5 total>
tools_used: <comma-separated tool names, or none