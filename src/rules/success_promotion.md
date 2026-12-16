## Rule Promotion

When a `(task_type, prompt_hash-prefix)` pattern completes successfully 5+ times with zero retries, emit a candidate rule containing the winning prompt skeleton and tool sequence, write it to `rules/candidates/`, and require one human approval before it moves to `rules/active/`.

Track promotion count per week in the metrics log.