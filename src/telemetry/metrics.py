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

## Daily rollup job

``src/telemetry/rollup.py`` reads ``logs/telemetry.jsonl`` for a given day
(default: the current UTC day) and writes ``data/daily_summary.json``::

    {
      "date": "2024-05-17",
      "task_count": 418,
      "latency_p50_ms": 940,
      "latency_p95_ms": 6120,
      "token_cost_usd": 17.44,
      "tokens_in": 1284000,
      "tokens_out": 341200,
      "success_rate": 0.962,
      "top_task_types": [
        {"task_type": "refactor", "count": 96, "success_rate": 0.979},
        {"task_type": "test_gen", "count": 88, "success_rate": 0.943},
        {"task_type": "doc_sync", "count": 61, "success_rate": 0.984}
      ]
    }

Computed fields:

* ``latency_p50_ms`` / ``latency_p95_ms`` — nearest-rank percentiles over
  ``duration_ms`` for the day.
* ``token_cost_usd`` — ``tokens_in`` and ``tokens_out`` priced at the
  configured per-model rates, summed across the day.
* ``success_rate`` — share of rows with ``success: true``.
* ``top_task_types`` — the ten most frequent ``task_type`` values, each with
  its own count and success rate, ordered by count descending.

The job is idempotent: rerunning it for a date rewrites that date's summary
rather than appending.  It exits cleanly when the input file is absent or
empty, writing a summary with ``task_count: 0`` and null percentiles.

## CLI

The rollup is surfaced through the ``system report`` command:

* ``system report --today`` — runs the rollup for the current UTC day and
  prints ``data/daily_summary.json`` as a table: task count, p50/p95 latency,
  token cost, success rate, and the top-10 task types.
* ``system report --trend 7d`` — rolls up the trailing seven UTC days and
  prints one row per day, plus a delta line comparing the last day against
  the seven-day mean for latency, cost, and success rate.

``--trend`` accepts any ``<n>d`` window; the flag is mutually exclusive with
``--today``.