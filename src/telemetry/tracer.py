# Tracing

## Overview

Every task execution is recorded as a structured trace. A trace contains one root **span** per task, with child spans for each tool call, model call, and retry. Traces are appended to `traces/YYYY-MM-DD.jsonl`, one JSON object per line, partitioned by the date the task started (UTC).

## Identifiers

- `trace_id` — generated once per task at task admission. It is immutable for the lifetime of the task and is propagated into:
  - every log line emitted by the task (field `trace_id`),
  - every knowledge base record written by the task (field `trace_id`),
  - every span in the trace.
- `span_id` — unique within a trace; identifies a single span.
- `parent_span_id` — `null` for the root task span; otherwise the `span_id` of the enclosing span.

## Span schema

```json
{
  "trace_id": "01JQ...",
  "span_id": "01JQ...",
  "parent_span_id": null,
  "kind": "task | tool | model | retry",
  "name": "task:summarize-inbox",
  "started_at": "2025-01-01T00:00:00.000Z",
  "ended_at": "2025-01-01T00:00:03.200Z",
  "status": "ok | error | cancelled",
  "attributes": {},
  "error": null
}
```

Span kinds:

- `task` — the root span, one per task.
- `tool` — one per tool invocation; `attributes` records tool name and arguments digest.
- `model` — one per model call; `attributes` records model, prompt token count, completion token count.
- `retry` — one per retry attempt; `attributes` records `attempt`, `backoff_ms`, and the `span_id` of the span being retried.

## Per-task trace record

The root `task` span carries a structured `task` payload so that per-task tracing can be consumed without walking child spans. This record is the substrate the rollup, the `trace` CLI, and the weekly regression job all read from.

```json
{
  "trace_id": "01JQ...",
  "span_id": "01JQ...",
  "parent_span_id": null,
  "kind": "task",
  "name": "task:summarize-inbox",
  "started_at": "2025-01-01T00:00:00.000Z",
  "ended_at": "2025-01-01T00:00:03.200Z",
  "status": "ok",
  "task": {
    "task_id": "task_01JQ...",
    "task_class": "summarize-inbox",
    "prompt_hash": "sha256:9f2c...",
    "tool_calls": [
      {"name": "search", "duration_ms": 412, "status": "ok"},
      {"name": "write_file", "duration_ms": 88, "status": "ok"}
    ],
    "input_tokens": 1840,
    "output_tokens": 312,
    "retry_count": 1,
    "outcome": "ok"
  },
  "attributes": {},
  "error": null
}
```

Field notes:

- `task_id` — the task's stable identifier; equals the task's identity used by the scheduler and by `trace <task_id>`.
- `task_class` — the task's class label; the grouping key for the hourly rollup.
- `prompt_hash` — hash of the effective prompt (system + user template, after rendering). Used to compare like-for-like tasks.
- `tool_calls[]` — one entry per tool invocation, in start order, with `name`, `duration_ms`, and `status` (`ok | error | cancelled`).
- `input_tokens` / `output_tokens` — totals across all model calls in the task.
- `retry_count` — number of retry attempts executed by the task.
- `outcome` — terminal task outcome: `ok | error | cancelled | timeout`.

The record is written once, on task completion, as the final line of the task's span group. It is append-only like every other span.

## Hourly rollup

On the hour boundary, a rollup job reads the previous hour's partitions and aggregates task records into `rollups/hourly/YYYY-MM-DD-HH.jsonl`, grouped by `task_class` and tool name:

```json
{
  "hour": "2025-01-01T00:00:00.000Z",
  "task_class": "summarize-inbox",
  "tool": "search",
  "count": 128,
  "p50": 390,
  "p95": 1140,
  "p99": 2380,
  "error_count": 3
}
```

- One row per (`hour`, `task_class`, `tool`). A row with `tool: null` carries the task-level duration percentiles for that class.
- `count` — number of task records contributing to the row.
- `p50`, `p95`, `p99` — duration percentiles in milliseconds (nearest-rank on the sorted sample).
- `error_count` — rows where the tool entry or task outcome was `error` or `timeout`.
- Rollups are append-only and idempotent per hour: re-running the job for an hour replaces that hour's file, never other hours.

## Storage

- Path: `traces/YYYY-MM-DD.jsonl`
- Append-only. Lines are never rewritten; a span is written once on completion.
- Rotation is by date only. No in-place compaction.
- Rollups: `rollups/hourly/YYYY-MM-DD-HH.jsonl`, one file per hour.

## Log propagation

All log lines for a task carry `trace_id`:

```json
{"ts":"2025-01-01T00:00:01.000Z","level":"info","trace_id":"01JQ...","msg":"tool started","tool":"search"}
```

## Knowledge base propagation

Every knowledge base record written during a task carries the originating `trace_id`:

```json
{"id":"kb_...","trace_id":"01JQ...","content":"...","created_at":"2025-01-01T00:00:02.000Z"}
```

## Replay

```
traces replay --trace-id <id>
```

Reconstructs the exact execution sequence for a trace by reading `traces/*.jsonl`, selecting spans with the matching `trace_id`, ordering them by `started_at` (ties broken by `span_id`), and rendering them as a tree via `parent_span_id`.

Options:

- `--trace-id <id>` — required. The trace to reconstruct.
- `--from <date>` / `--to <date>` — restrict the date partitions scanned (default: all).
- `--format text|json` — output rendering (default: `text`).

Exit status is `0` if the trace is found, `3` if no spans match `--trace-id`.

## Trace CLI

```
traces trace <task_id>
```

Reconstructs a single task's full timeline: the root task record (including `task_class`, `prompt_hash`, `tool_calls[]`, token totals, `retry_count`, and `outcome`) followed by every child span in `started_at` order, indented under its parent.

Options:

- `--from <date>` / `--to <date>` — restrict the date partitions scanned (default: all).
- `--format text|json` — output rendering (default: `text`).
- `--spans-only` — omit the task record header and render only the span tree.