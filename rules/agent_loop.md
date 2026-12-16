# Agent Loop Specification

## Mandatory Steps

### PRE-TASK
Query `knowledge/base.jsonl` by `task_signature`. If a match with `confidence >= 0.8` exists, reuse its `winning_prompt` and `tool_sequence` as the starting plan and log `kb_hit=true`.

### POST-TASK
On success, if no `kb_hit` or if latency/tokens deviated >25% from the stored exemplar, append the new trace as a candidate entry with `status=pending_review`.

## Guard
Never write more than 1 entry per `task_signature` per day. This bounds KB growth.