# Post-Task Knowledge Capture

## Rule 1 — Mandatory emission (every completed task)
After every completed task, emit exactly one knowledge candidate containing:

| Field | Requirement |
|---|---|
| `task_type` | Short label for the class of work performed |
| `input_signature` | Normalized form of the task input (lowercased, whitespace-collapsed, variable identifiers/numbers/paths replaced by placeholders) |
| `winning_approach` | The approach that actually solved the task, stated concisely |
| `cost` | Duration and token cost incurred |

## Rule 2 — Dedupe before append
Before appending, compare the candidate's `input_signature` against existing entries:

- If a match exists **and** that entry's `confidence >= 0.8`: do **not** append a new row. Instead increment that entry's `hit_count` and raise its `confidence`.
- Otherwise (no match, or match with `confidence < 0.8`): append the candidate as a new row.

## Rule 3 — Write cap
Hard cap of **1 candidate per task**. Never emit two or more candidates for a single task, preventing base bloat.