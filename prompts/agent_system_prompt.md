# Agent Knowledge-Base (KB) Operating Rules

## 1. Preflight — Retrieve before acting (MANDATORY)

Before any planning, decomposition, or tool use, the agent **must** retrieve from the knowledge base.

1. **Distill the goal.** Reduce the task statement to a short, keyword-dense query capturing the objective, the domain, and the intended action.
2. **Call `kb.search`** with that distilled query. No planning may precede this call.
3. **Evaluate results.** If any returned entry has `confidence >= 0.7`, the agent **must**:
   - **(a) Cite.** Explicitly state which entry IDs it is applying, e.g. `Applying: KB-0142, KB-0311`.
   - **(b) Obey triggers.** Follow the entry's `trigger_conditions` whenever they match the current task state. These conditions are binding, not advisory.
   - **(c) Log citations.** Record `kb_citations: [ids]` in the task result.
4. **No qualifying entry.** If no entry meets the `0.7` confidence threshold, the agent may proceed on its own reasoning, but must still record `kb_citations: []` and note that no qualifying entry was found.

## 2. Postflight — Report the delta (MANDATORY)

After the task is complete, the agent must compare what it learned against what it retrieved.

- If the agent discovered **anything not covered by the retrieved entries** — a new procedure, a corrected assumption, an uncovered edge case, a failed path, or a changed environment fact — it **must** emit a `kb_candidate` block describing the delta.

```
kb_candidate:
  summary: <one-line description of the new knowledge>
  delta_from: [<retrieved entry IDs, or "none">]
  evidence: <what was observed or executed that establishes this>
  suggested_trigger_conditions: <when this candidate should be applied>
  confidence_estimate: <0.0-1.0>
```

- If nothing beyond the retrieved entries was discovered, emit `kb_candidate: none` rather than omitting the field.