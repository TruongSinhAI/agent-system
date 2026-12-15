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

## Non-binary success telemetry

``success`` is a rollup convenience, not the unit of measurement.  The
telemetry path records the non-binary signal for every task so that
"did it work" can be answered without collapsing the answer to a bit:

* ``duration_ms`` — wall-clock duration, the value the latency percentiles
  are computed over.
* ``latency_p50_ms`` / ``latency_p95_ms`` — nearest-rank percentiles of
  ``duration_ms`` over the requested window, reported per task type and
  overall.
* ``token_in`` / ``token_out`` and ``estimated_cost_usd`` — token spend and
  its priced equivalent, summed per window and divided by task count to give
  cost-per-task.
* ``retry_count`` — retries beyond the first attempt; the window-level retry
  rate is the share of tasks with ``retry_count > 0``, reported next to the
  success rate rather than instead of it.
* ``tool_calls`` — total invocations, so a task that "succeeded" with forty
  tool calls is distinguishable from one that succeeded with four.

``GET /metrics/summary?window=1d|7d|30d`` exposes the rollup over HTTP and
returns throughput, latency percentiles, cost-per-task, and retry rate::

    {
      "window": "7d",
      "since": "2024-05-11T00:00:00Z",
      "task_count": 2914,
      "throughput_per_hour": 17.4,
      "latency_p50_ms": 961,
      "latency_p95_ms": 6488,
      "cost_per_task_usd": 0.0412,
      "total_cost_usd": 120.1,
      "retry_rate": 0.118,
      "success_rate": 0.961
    }

``window`` is one of ``1d``, ``7d``, or ``30d`` and defaults to ``7d``; an
unrecognised value is a 400.  The response is computed from the persistent
store, not from the live JSONL tail, so it is safe to call at any time.

## Persistent store

Rows are persisted to a rolling store so 7-day and 30-day trends survive
restarts.  The store is Parquet by default at
``data/telemetry/telemetry.parquet``, with SQLite at
``data/telemetry/telemetry.sqlite`` when ``$TASK_TELEMETRY_BACKEND=sqlite``
is set; both are fed by the same append path and either can be read by the
rollup and the endpoint.

* The store is partitioned by UTC day (``date=YYYY-MM-DD``) and compacted on
  rollover, so a window read touches only the partitions it needs.
* Retention is 30 days by default (``$TASK_TELEMETRY_RETENTION_DAYS``); older
  partitions are dropped on compaction, which is what bounds the 30d window.
* Writes are flushed per task and the store is recovered from the last
  committed partition on startup, so a restart loses at most the in-flight
  task, never a day of history.
* The JSONL files remain the append-only source of truth; the store is a
  derived index and can be rebuilt from them with
  ``system telemetry rebuild --since <date>``.

## Daily rollup job

``src/telemetry/rollup.py`` reads ``logs/telemetry.jsonl`` for a given day
(default: the current UTC day) and writes ``data/daily_summary.json``::

    {
      "date": "2024-05-17",
      "task_count": 418,
      "latency_p50_ms": 940,
      "latency_p95_ms": 6120,
      "token_cost_usd": 17.44,
      "tokens_in": 1