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
- `stage` — one per pipeline stage executed by a task; see [Stage-level tracing](#stage-level-tracing).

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

## Per-step trace records

In addition to spans, every tool invocation emits one structured **step record** — a single JSON line appended to the same date partition as the trace. Step records are the flat, query-friendly view of a task: they can be scanned and filtered without reconstructing the span tree.

```json
{"task_id":"task_01JQ...","step_index":0,"tool_name":"search","args_hash":"sha256:4ab1...","latency_ms":412,"status":"ok","retry_of":null}
{"task_id":"task_01JQ...","step_index":1,"tool_name":"write_file","args_hash":"sha256:77de...","latency_ms":88,"status":"ok","retry_of":null}
{"task_id":"task_01JQ...","step_index":2,"tool_name":"write_file","args_hash":"sha256:77de...","latency_ms":95,"status":"ok","retry_of":1}
```

Field notes:

- `task_id` — the task the step belongs to; the join key to the root task record.
- `step_index` — zero-based position of the step within the task, assigned in start order. Gaps never occur; a retried invocation consumes a new index.
- `tool_name` — the tool invoked.
- `args_hash` — digest of the rendered tool arguments. Two steps with the same `tool_name` and `args_hash` are the same logical call.
- `latency_ms` — wall-clock duration of the invocation, in milliseconds.
- `status` — `ok | error | cancelled`.
- `retry_of` — `null` for a first attempt; otherwise the `step_index` of the invocation being retried.

Step records are written once, immediately after the invocation completes, and are append-only. They mirror the `tool` spans one-for-one; the span carries the tree position, the step record carries the flat ordering.

## Stage-level tracing

A structured tracer wraps stage execution so that per-stage timing and cost are captured without hand-written instrumentation at each call site. The tracer is used as a context manager:

```python
with tracer.span(task_id, "retrieve") as stage:
    docs = search(query)
    stage.add_tool_call("search", duration_ms=412, status="ok")
    stage.add_tokens(input_tokens=900, output_tokens=0)
```

`tracer.span(task_id, stage)` records:

- `started_at` on entry and `ended_at` on exit, including the normal, exception, and cancellation paths — the span is closed in a `finally` block, so a raising stage still produces exactly one span with `status: "error"` and the exception type and message in `error`.
- per-stage token counts (`input_tokens`, `output_tokens`), accumulated across every model call made inside the stage.
- per-stage tool counts (`tool_calls`, `tool_errors`), accumulated across every tool invocation made inside the stage.
- `retry_count` for the stage, incremented by the retry wrapper around the stage body.

Stage spans are emitted with `kind: "stage"` and `parent_span_id` set to the enclosing stage's `span_id` (or the root `task` span for a top-level stage), so the stage tree nests under the task.

### TraceCollector and write batching

Spans are not written synchronously. They are handed to a `TraceCollector`, which batches them in memory and flushes to `traces/YYYY-MM-DD.jsonl` when either bound is reached:

- **25 spans**, or
- **5 seconds** since the last flush,

whichever comes first. The collector is per-process, drains on task completion regardless of batch state, and is drained again on interpreter exit so no span is lost. A flush is a single append of the buffered lines, so a batch never interleaves with another writer's lines.

The measured cost of tracing is under **5 ms of added overhead per task**: the per-span work is a dict construction and a list append, with no I/O, no clock reads beyond the