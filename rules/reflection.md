# KB Integration Rules (Mandatory)

## Pre-Task Rule: Retrieve Before Planning
Before any planning begins, the agent MUST call:

```
kb.query(task_embedding, k=5)
```

- The retrieved entries MUST be included in the plan context.
- The KB entry IDs consulted at task start MUST be recorded for citation in the post-task reflection.
- If the query returns no relevant entries, the agent MUST note "no prior KB matches" in the plan context.

## Post-Task Rule: Reflect After Every Task
After every task completes, the agent MUST evaluate whether it encountered a pattern not already present in the KB. A pattern counts as novel if it is any of:

- a novel error class,
- non-obvious tool sequencing,
- a workaround,
- a near-miss event.

If a novel pattern is found, the agent MUST emit a candidate entry via `kb promote` containing:

- **condition** — when the pattern applies,
- **action** — what to do,
- **confidence** — the agent's confidence in the entry,
- **tags** — relevant tags for retrieval.

The reflection MUST also cite the KB entry IDs consulted at task start.

## Bloat Caps
- Maximum **1** new entry per task.
- Maximum **10** new entries per day.

Once a cap is reached, no further `kb promote` calls are made until the cap window resets.