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

## Storage

- Path: `traces/YYYY-MM-DD.jsonl`
- Append-only. Lines are never rewritten; a span is written once on completion.
- Rotation is by date only. No in-place compaction.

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