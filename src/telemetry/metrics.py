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

### Slow success detector

Alongside the existing pass/fail counter, a slow success detector watches
for tasks that complete successfully but do so expensively.  For every
completed task it records three fields into a rolling 7-day window:

- ``duration_ms`` -- wall-clock duration of the task,
- ``token_cost`` -- total token cost across all attempts,
- ``tool_call_count`` -- number of tool invocations made.

On each write the window is recomputed per ``task_type``, yielding a p50
and a p95 for both ``duration_ms`` and ``token_cost``.  A task is flagged
as a ``degraded_success`` when it exceeds **2x** its task type's p95
duration **or** **3x** its task type's p95 token cost; either condition
alone is sufficient.  Flagged tasks are emitted to a separate
``degraded_success`` counter rather than the pass/fail counter, so a
slow-but-correct run never registers as a failure and never disappears
from view.

The daily digest surfaces both counters on one line, e.g.
``failed: 0, degraded: N``, where ``N`` is the number of
``degraded_success`` events recorded in the last 24 hours.  A non-zero
``degraded`` count with a zero ``failed`` count is the signature this
detector exists to catch: the pipeline is green while individual tasks
have drifted well past their own baseline.