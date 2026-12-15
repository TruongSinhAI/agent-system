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

## Post-Task Rule: Inefficiency Triggers
After any task completes, the agent MUST evaluate three triggers. A trigger fires if:

- **(a)** latency exceeded the p95 of the last 100 same-type tasks,
- **(b)** `tool_calls` exceeded 1.5x the median for that `task_type`,
- **(c)** any retry, fallback, or self-correction occurred.

If any trigger fires, the agent MUST write a knowledge entry tagged `inefficiency` describing what was suboptimal and the correction applied.

## Post-Task Rule: No-Entry for Clean Runs
A task that succeeds on the first attempt with median latency and median tool count writes NO entry. This keeps the base low-noise.

## Bloat Caps
- Maximum **1** new entry per task.
- Maximum **10** new entries per day.

Once a cap is reached, no further `kb promote` calls are made until the cap window resets.