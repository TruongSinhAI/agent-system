## Retrieval-Augmented Pre-Flight

Before any task is dispatched, the scheduler performs a bounded retrieval step against the task knowledge base and injects the result into the system prompt.

### Step

1. **Compute signature.** Derive `task_signature` from the task's normalized title, capability tags, and target artifact types.
2. **Recall.** Call `kb.recall(task_signature, k=3)`.
3. **Gate.** Skip silently (no injection, no prompt mutation) when:
   - the index is empty, or
   - the top result's similarity score `< 0.55`.
4. **Inject.** Otherwise insert the block below into the system prompt, immediately after the role preamble and before the task body.
5. **Log.** Record `retrieval_hit` on the task record: `true` when a block was injected, `false` when skipped for any reason.

### Injected block

```
## Prior art (top 3 similar past tasks) — approach, tools used, duration, gotchas
1. <title> — sim <score> | approach: <one line> | tools: <list> | duration: <n>m | gotchas: <one line>
2. <title> — sim <score> | approach: <one line> | tools: <list> | duration: <n>m | gotchas: <one line>
3. <title> — sim <score> | approach: <one line> | tools: <list> | duration: <n>m | gotchas: <one line>
```

### Bounds

- Hard cap: **~600 tokens** for the whole block. Truncate per-entry `gotchas` first, then `approach`, then drop entries from the tail until under cap. Never drop entry 1.
- Each entry renders on a single line; no nested lists, no code fences inside the block.

### Task record fields

| field | type | meaning |
|---|---|---|
| `retrieval_hit` | bool | block was injected |
| `retrieval_top_sim` | float | similarity of rank-1 result, `null` if skipped |
| `retrieval_tokens` | int | token count of injected block |

Hit rate is measured as `sum(retrieval_hit) / count(tasks)` over any task window.