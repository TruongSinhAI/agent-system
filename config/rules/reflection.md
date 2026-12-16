# Task Rules

## End-of-Task Reflection (mandatory)
Before marking a task complete, emit a REFLECT block with the following fields:

- `pattern_used`: the approach or pattern applied to complete the task.
- `reusable_insight`: one sentence, imperative.
- `confidence`: 0-1.

If `reusable_insight` is non-trivial, write it to the knowledge base via `KB.upsert`.

## Pitfall Capture (mandatory)
Any task whose first attempt required a retry or a correction must write a `pitfall` entry recording:

- the failing condition, and
- the fix.