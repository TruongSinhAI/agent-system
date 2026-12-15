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
      "verifier_score": 0.87,
      "schema_valid": true,
      "error_class": null
    }

Timing is captured as two timestamps, ``started_at`` and ``finished_at``
(both UTC, ISO-8601), with ``latency_ms`` derived as their difference and
stored alongside for convenience.  ``duration_ms`` is recorded as the
wall-clock duration of the task and is kept alongside ``latency_ms`` so the
slow-success detector and the rollup share one authoritative value.  The
timestamps are authoritative: if ``finished_at`` is missing (process killed
mid-task) ``latency_ms`` / ``duration_ms`` are ``null`` rather than a
fabricated zero.  ``tokens_in`` / ``tokens_out`` are the prompt and
completion token totals across all attempts, and ``estimated_cost_usd`` is
derived from those counts using the current rate table at write time -- it
is an estimate, never recomputed on read.

``retry_count`` counts retries *attempted* before the task reached a
terminal state.  ``tool_calls_count`` counts tool invocations made across
all attempts, ``cache_hit`` records whether the run was served from cache,
and ``task_signature`` is a stable hash of the task's defining inputs so
identical work can be aggregated by volume.  Any task with
``retry_count > 0`` is also appended to the failure log even when its final
``status`` is ``success``: these "soft failures" are written with
``outcome_detail`` carrying the retry reason so a task that ultimately
succeeded but needed retries never disappears from the failure view.

## Metrics collector

A second collector records per-task execution metrics for every run and
persists them to ``data/metrics/timeseries.jsonl`` (one JSON object per
line, append-only).  Each line carries:

- ``duration_ms`` -- wall-clock duration of the execution,
- ``tokens_in`` / ``tokens_out`` -- prompt and completion token