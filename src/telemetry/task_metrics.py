#!/usr/bin/env python3
"""
metrics.py -- per-task metrics collection for the agent runtime.

Records, for every task the agent executes:

  * duration_ms           wall-clock time from task start to task completion
  * token_in / token_out  prompt + completion tokens (streamed usage updates)
  * tool_call_count       number of tool invocations
  * retry_count           number of retries (tool retries + whole-task retries)
  * task_type             free-form label for the kind of work performed
  * cost_usd              derived from token_in/token_out and the model rate card
  * validation            result of the output-validation check (if any)
  * corrected             whether the user re-prompted / corrected within
                          CORRECTION_WINDOW_S seconds of completion
  * silent_failure        task was reported "success" but was immediately
                          corrected by the user
  * quality               heuristic 0-1 quality score (see `quality_score`)

Per-task records are persisted as JSON Lines to `metrics/tasks.jsonl`
(append-only, one record per task, flushed on every mutation so a crash never
loses data).

Two rollups are derived from those records and appended to
`metrics/daily.jsonl`:

  * a 7-day trend  -- throughput, p50/p95 latency, cost per task, retry rate
  * a per-task-type breakdown -- the same rollups sliced by `task_type`

CLI
---
    python metrics.py status --metrics
    python metrics.py status --metrics --json
    python metrics.py status --metrics --metrics-file metrics/tasks.jsonl
    python metrics.py start --task-id T1 --model gpt-4o --task-type refactor
    python metrics.py complete --task-id T1 --status success \\
        --tokens-in 1200 --tokens-out 340 --tool-calls 3 --retries 1
    python metrics.py report daily
    python metrics.py report daily --format markdown --days 7
    python metrics.py report daily --format table --no-write

`status --metrics` prints p50/p95 duration, cost per task, quality mean and the
"silent failure" rate (tasks marked success but immediately corrected).
`report daily` renders a compact terminal table plus a Markdown summary