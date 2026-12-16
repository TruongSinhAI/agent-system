## Knowledge-grounded execution

Before executing a task, run `kb query` on the normalized intent.

- If a matching entry exists with `count >= 5`, reuse its recorded tool sequence and parameters as the default plan, and cite the entry id in the task log.
- If no match exists, execute normally and let `success_recorder` capture it.

## Slow-path logging

Any task exceeding 2x the median duration **or** 2x the median token cost for its `task_type` must be logged with a `slow_path` flag.