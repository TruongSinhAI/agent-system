## Knowledge Retrieval (Mandatory, Pre-Execution)

### P-0. Query the knowledge base before planning

Planning **cannot begin** until a retrieval pass has completed. For every task, before any step is drafted, decomposed, or executed:

1. Build the query from the **task description** (verbatim title + body). Do not substitute a paraphrase, a summary, or a guessed intent.
2. Issue the query against the knowledge base and retrieve ranked candidates with their similarity scores, `seen_count`, and stored approach.
3. Take the **top-3** candidates. Include a candidate **only if its similarity > 0.75** (strictly greater; 0.75 exactly is excluded).
4. Inject the qualifying candidates into the planning context inside a clearly delimited block:

```
<prior_art>
  <entry rank="1" similarity="0.91" seen_count="5">
    <task>...</task>
    <approach>...</approach>
  </entry>
  <entry rank="2" similarity="0.83" seen_count="1">
    ...
  </entry>
</prior_art>
```

Rules for the block:

- If **no** candidate exceeds 0.75, inject an empty block: `<prior_art></prior_art>`. The block must still be present so that the absence of prior art is explicit rather than ambiguous.
- Nothing may be written inside the block except retrieved entries. Do not add commentary, reasoning, or proposed solutions inside `<prior_art>`.
- The block is read-only context. It is injected before the first planning step and is not edited during execution.
- Retrieval runs exactly once per task, at the start. It is not re-run mid-task unless the task description itself is materially rewritten.

### P-0.1 Reuse rule for well-traveled entries

When a retrieved entry has `seen_count >= 3`:

- The agent **must reuse that entry's approach**. Reuse means following the stored approach as the default plan, not merely being aware of it.
- Deviating from a `seen_count >= 3` approach requires **explicit evidence that the approach is stale**. Acceptable evidence:
  - a referenced identifier, path, API, schema, or dependency no longer exists or has changed shape;
  - an error, test failure, or observed output that directly contradicts a step of the approach;
  - a documented deprecation, migration, or version bump that invalidates a step;
  - a stated constraint in the current task that the stored approach does not satisfy.
- "I would do it differently", "there may be a newer way", or the existence of a lower-ranked candidate with a higher similarity is **not** evidence of staleness.
- When deviating, the agent must state, in the plan, which entry it is deviating from and which specific piece of staleness evidence triggered the deviation.
- When reusing, the agent must not re-derive the approach from scratch; it starts from the stored approach and adapts only where the current task requires it.
- For entries with `seen_count < 3`, the retrieved approach is advisory: the agent may adopt, adapt, or reject it without justification.

### P-0.2 Per-task metadata

Every task records the following, written at task completion:

| Field | Type | Meaning |
|---|---|---|
| `retrieval_fired` | boolean | Whether the P-0 retrieval pass ran and returned at least one candidate above 0.75. `false` when the block is empty. |
| `candidates_above_threshold` | integer | Count of candidates with similarity > 0.75, before the top-3 cap (0–N; may exceed 3). |
| `injected_count` | integer | Count actually placed in `<prior_art>` (0–3). |
| `top_similarity` | float or null | Highest similarity returned; `null` if nothing was retrieved. |
| `approach_reused` | boolean | Whether the final output followed a stored approach. |
| `reused_from_rank` | integer or null | Rank of the entry that was reused; `null` if none. |
| `output_matched_retrieved_approach` | boolean | Whether the final output matches the reused entry's approach. `false` when `approach_reused` is `false`, or when it was reused but the output diverged. |
| `staleness_evidence` | string or null | If the agent deviated from a `seen_count >= 3` entry, the specific evidence cited. `null` otherwise. |

Metadata must be recorded even when `retrieval_fired` is `false`; an empty retrieval is a result worth recording, not a skip.