#!/usr/bin/env python3
"""
metrics.py -- per-task metrics collection for the agent runtime.

Task records
------------
Every task the agent executes is recorded as a single structured row:

  * task_id                 unique identifier of the task
  * ts                      UTC timestamp of task completion (ISO-8601)
  * ok                      bool -- task finished without error
  * retries                 number of retries (tool retries + whole-task retries)
  * fallback_used           bool -- a fallback model/path was used
  * tool_calls              number of tool invocations
  * latency_ms              wall-clock time from task start to task completion
  * tokens_in               prompt tokens (streamed usage updates)
  * tokens_out              completion tokens (streamed usage updates)
  * cost_usd                derived from tokens_in/tokens_out and the rate card
  * kb_entries_consulted    number of knowledge-base entries read
  * kb_entries_hit          number of consulted entries that were actually used

There is no backfill: collection starts at deploy, so the store is expected to
be empty before the first task and to contain only post-deploy rows.

Persistence
-----------
Records are appended to `metrics/tasks.parquet` (Apache Parquet, append-only).
Each mutation appends a single-row fragment and flushes, so a crash never loses
data. Reads go through the parquet reader; no JSON Lines sidecar is kept.

Aggregation helpers
-------------------
Derived from the parquet store over an arbitrary window:

  * p50_latency_ms / p95_latency_ms  latency percentiles
  * retry_rate                      share of tasks with retries > 0
  * cost_per_task                   mean cost_usd per task

CLI
---
    python metrics.py status --metrics
    python metrics.py status --metrics --json
    python metrics.py status --metrics --metrics-file metrics/tasks.parquet
    python metrics.py start --task-id T1 --model gpt-4o --task-type refactor
    python metrics.py complete --task-id T1 --status success \\
        --tokens-in 1200 --tokens-out 340 --tool-calls 3 --retries 1
    python metrics.py report daily
    python metrics.py report daily --format markdown --days 7
    python metrics.py report daily --format table --no-write
    agent metrics summary --window 24h

`status --metrics` prints p50/p95 latency, retry rate, cost per task and the
fallback rate over the stored window.
`agent metrics summary --window 24h` renders the same rollups for the trailing
24 hours as a compact terminal table.
`report daily` renders a compact terminal table plus a Markdown summary