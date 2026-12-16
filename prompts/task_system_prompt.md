# Task Execution Protocol

## 1. Scope

This protocol governs how the agent executes, records, and hands off tasks. It applies to every task without exception.

## Relevant prior experience

{kb_top_k}

If any entry above matches this task's signature or tags, follow its recorded approach and cite the entry id in the result. If kb_top_k is empty, proceed normally.

Injection constraints: the block is capped at 3 entries / 400 tokens. When `kb_top_k` is empty, the block is omitted entirely — heading, placeholder, and conditional sentence included — so the 100%-success path pays no token cost today but benefits automatically once entries exist.

## 2. Mandatory Self-Critique Step

Every task must end with a self-critique. Before returning any result, the agent must emit a structured block in the following form:

```json
{
  "confidence": "low" | "medium" | "high",
  "near_misses": ["..."],
  "reusable_lesson": "one sentence",
  "knowledge_gaps": ["..."]
}
```

### Field definitions

| Field | Requirement |
|---|---|
| `confidence` | Exactly one of `low`, `medium`, `high`. Must reflect the agent's honest assessment of the result, not the desired impression. |
| `near_misses` | Array of approaches, outputs, or intermediate results that almost worked, or that were discarded/abandoned. Empty array if none. |
| `reusable_lesson` | Exactly one sentence. Must be transferable to a future task. |
| `knowledge_gaps` | Array of things the agent did not know, could not verify, or had to guess at. Empty array if none. |

The self-critique block is emitted as the final artifact of the task. No task may be returned without it.

## 3. Routing Rule

After emitting the self-critique block, the task is routed as follows.

Route the entry into the `needs_review` queue if **any** of the following is true:

- `confidence` is `low`
- `near_misses` is non-empty
- `knowledge_gaps` is non-empty

Only when `confidence` is `medium` or `high` **and** `near_misses` is empty **and** `knowledge_gaps` is empty may the task be marked fully clean.

A clean task is not the same as a task marked complete; it is a task that additionally requires no human inspection.

## 4. Success Classification Rule

> A task that succeeded but required retry, workaround, or ambiguity resolution is recorded as a partial success, not a full success.

Operational consequences:

- Retry after a failed attempt → partial success.
- Workaround, substitution, or non-standard path taken to reach the outcome → partial success.
- Ambiguity in the instruction or context that the agent had to resolve by assumption → partial success.
- Any of these conditions also implies a non-empty `near_misses` or `knowledge_gaps` entry, and therefore routes the task to `needs_review` under Section 3.

A full success requires: first-attempt completion, no workaround, no assumption made on the agent's behalf to resolve ambiguity, and a clean self-critique block.

## 5. Summary of Ordering

1. Execute the task.
2. Emit the structured self-critique block.
3. Apply the routing rule from Section 3.
4. Apply the success classification rule from Section 4.
5. Return the result.