Task telemetry: per-task metrics, emitted as JSON lines and rolled up daily.

Replaces the old binary success/failure counter with structured collection.
Every completed task appends exactly one JSON line to
``logs/metrics.jsonl`` (override with ``$TASK_METRICS_PATH``)::

    {
      "schema_version": 3,
      "task_id": "task-0187",
      "task_type": "refactor",
      "started_at": "2024-05-17T09:12:43.228090Z",
      "finished_at": "2024-05-17T09:12:44.512310Z",
      "latency_ms": 1284,
      "duration_ms": 1284,
      "tokens_in": 3120,
      "tokens_out": 842,
      "estimated_cost_usd": 0.0418,
      "outcome": "unverified_success",
      "outcome_detail": "degraded_retry",
      "status": "success",
      "retry_count": 1,
      "tool_calls": 6,
      "tool_calls_count": 6,
      "cache_hit": false,
      "task_signature": "9f2c1a7b4e",
      "verification_method": "schema_check",
      "verification_signal": {
        "kind": "assertion",
        "result": "pass",
        "judge": null,
        "score": 0.87
      },
      "verification_score": 0.87,
      "verifier_score": 0.87,
      "schema_valid": true,
      "error_class": null
    }

Timing is captured as two timestamps, ``started_at`` and ``finished_at``
(both UTC, ISO-8601), with ``latency_ms`` derived as their difference and
stored alongside for convenience.  ``duration_ms`` is recorded as the
wall-clock duration of the task and is kept alongside ``latency_ms`` so the
slow-success detector and the rollup share one authoritative value.  The
timestamps are authoritative: if ``finished_at`` is missing (process

## Metrics collector

A metrics collector appends one JSONL row per completed task to
``logs/telemetry.jsonl`` (override with ``$TASK_TELEMETRY_PATH``).  The row
is intentionally narrow — one flat record per task, no nesting — so it can be
streamed, grepped, and loaded by the rollup without parsing the richer
``logs/metrics.jsonl`` envelope:

    {
      "ts": "2024-05-17T09:12:44.512310Z",
      "task_id": "task-0187",
      "task_type": "refactor",
      "duration_ms": 1284,
      "token_in": 3120,
      "token_out": 842,
      "tool_calls": 6,
      "retry_count": 1,
      "success": true
    }

Field notes:

* ``ts`` — the task's ``finished_at`` value, ISO-8601 UTC.  Rows are appended
  in completion order, so the file is append-only and time-ordered.
* ``duration_ms`` — the same wall-clock value written to ``duration_ms`` in
  ``logs/metrics.jsonl``; the collector never recomputes it.
* ``token_in`` / ``token_out`` — prompt and completion tokens for the task.
* ``tool_calls`` — total tool invocations, including failed ones.
* ``retry_count`` — retries beyond the first attempt (``0`` means clean).
* ``success`` — boolean, derived from ``status == "success"``.  A task that
  succeeded only after a degraded retry still reports ``success: true``; the
  retry is visible in ``retry_count``.

The collector is best-effort: a write failure is logged and never propagates
into the task result, so telemetry can never fail a task.

## MetricsCollector

``MetricsCollector`` is the collector proper: it records four dimensions per
task, not just pass/fail, so that "did it work" and "what did it cost" can be
answered from the same row.  The four dimensions are:

* ``duration_ms`` — wall-clock duration of the task, copied from the
  authoritative value already computed for ``logs/metrics.jsonl``.
* ``token_cost`` — priced cost of the task in USD, derived from
  ``tokens_in`` / ``tokens_out`` and the per-model price table; this is the
  same quantity as ``estimated_cost_usd`` above, renamed for the narrow row.
* ``tool_call_count`` — total tool invocations, including failed ones, so a
  task that "succeeded" with forty calls is distinguishable from one that
  succeeded with four.
* ``retry_count`` — retries beyond the first attempt; ``0`` means the task
  succeeded on its first attempt.

Rows are persisted to a per-day file, ``metrics/daily/YYYY-MM-DD.jsonl``
(override the directory with ``$TASK_METRICS_DAILY_DIR``), where the date is
the UTC day of the task's ``finished_at``.  One file per day keeps the write
path append-only and makes a window read a bounded set of file opens::

    metrics/daily/2024-05-17.jsonl

    {"ts":"2024-05-17T09:12:44.512310Z","task_id":"task-0187","task_type":"refactor","duration_ms":1284,"token_cost":0.0418,"tool_call_count":6,"retry_count":1,"success":true}

The collector owns no scheduling and no buffering policy beyond the per-row
flush; it is a pure append path over the four dimensions above.

### Wiring into the task executor

The collector is registered as a single post-task hook on the task executor,
so no call site changes are needed.  Every completion path — success,
degraded retry, failure, and cancellation — already funnels through the
executor's post-task hook list, and the collector occupies exactly one slot
in that list:

    executor.register_post_task_hook(MetricsCollector())

Because the hook is invoked by the executor rather than by callers, adding or
removing the collector touches one line and no task implementation.  The hook
receives the finished task record and reads the four dimensions off it; it
never recomputes them, so the narrow row cannot drift from
``logs/metrics.jsonl``.  As with the telemetry collector, a write failure is
logged and swallowed, so telemetry can never fail a task.

### stats CLI

``stats`` prints a 7-day table over the daily files, one row per
``task_type``, plus an ``ALL`` row::

    $ stats --days 7

    task_type   n     p50_ms   p95_ms   mean_cost_usd   mean_tool_calls   retry_rate
    refactor    812   940      6210     0.0431          7.2               0.124
    review      1104  410      1880     0.0118          2.1               0.041
    scaffold    640   2310     11400    0.0902          14.6              0.203
    ALL         2556  880      5980     0.0412          7.1               0.118

Column notes:

* ``p50_ms``