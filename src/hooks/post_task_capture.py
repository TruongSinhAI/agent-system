#!/usr/bin/env python3
"""kb — knowledge-base capture hook for task completion.

Fires automatically on every task completion (success AND failure) and is also
exposed as a CLI:

    kb capture --task-id <id> --outcome success
    kb list --tag <tag> --limit 20
    kb hook --task-id <id> --task-type build --latency-ms 4210

Both `capture` and `hook` accept --dry-run, which prints the entry that would be
written without touching the store.

`hook` is the automatic post-task hook. It appends a structured telemetry
record:

    {task_id, timestamp, task_type, prompt_hash, tools_used[], input_tokens,
     output_tokens, latency_ms, retry_count, success, one_line_summary}

Only records whose latency falls in the top or bottom decile of the current
day's latencies, or whose retry_count > 0, get a generated `lesson` field via a
cheap LLM call; everything else is stored as raw telemetry. The hook is gated
by the config flag `kb.auto_capture: true` and the store is capped at
500 entries/day, evicting the lowest-relevance raw records first (FIFO within
equal relevance).

Store: knowledge/entries.jsonl  (one JSON object per line, append-only except
for the dedupe path which rewrites the matched line in place).

Entry schema:
    {
      "id":              str,   # stable content hash, used for dedupe rewrites
      "trigger_pattern": str,   # normalized trigger that produced the task
      "task_type":       str,   # e.g. "build", "test", "deploy", "refactor"
      "tag":             str,   # primary tag for `kb list --tag`
      "outcome":         str,   # "success" | "failure"
      "summary":         str,
      "duration_ms":     int,
      "hits":            int,   # times this entry has been re-observed
      "durations_ms":    [int], # every observed duration, oldest first
      "created_at":      str,   # ISO-8601, first observation
      "updated_at":      str    # ISO-8601, most recent observation
   