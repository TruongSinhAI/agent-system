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
      "tokens_in": 3120,
      "tokens_out": 842,
      "estimated_cost_usd": 0.0418,
      "outcome": "unverified_success",
      "outcome_detail": "degraded_retry",
      "status": "success",
      "retry_count": 1,
      "tool_calls": 6,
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
stored alongside for convenience.  The timestamps are authoritative: if
``finished_at`` is missing (process killed mid-task) ``latency_ms`` is
``null`` rather than a fabricated zero.  ``tokens_in`` / ``tokens_out`` are
the prompt and completion token totals across all attempts, and
``estimated_cost_usd`` is derived from those counts using the current rate
table at write time -- it is an estimate, never recomputed on read.

``retry_count`` counts retries *

## Metrics collector

A second collector records per-task execution metrics for every run and
persists them to ``data/metrics/timeseries.jsonl`` (one JSON object per
line, append-only).  Each line carries:

- ``latency_ms`` -- wall-clock duration of the execution,
- ``tokens_in`` / ``tokens_out`` -- prompt and completion token totals,
- ``tool_calls_count`` -- number of tool invocations made,
- ``retry_count`` -- number of retries attempted,
- ``cache_hit`` -- whether the run was served from cache.

The file is kept under a 1-day rolling window: on write, lines older than
24 hours are trimmed, so the collector never grows unbounded and always
reflects recent behaviour.

### Reporting

``metrics summary`` reads the rolling window and reports:

- p50 / p95 / p99 latency,
- mean tokens per execution,
- the top-5 slowest task types.

``metrics regress --baseline 7d`` compares the current window against the
prior 7-day baseline and alerts when p95 latency or mean token cost rises
by more than 25%.