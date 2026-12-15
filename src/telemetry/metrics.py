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

## Latency / cost telemetry layer

On top of the per-task records above, a latency/cost telemetry layer
records, per task: ``duration_ms``, ``token_in``, ``token_out``,
``tool_call_count``, and ``retry_count``.  These are the same values the
per-task JSON lines carry, projected into the telemetry schema so the
aggregation path never has to re-read ``logs/metrics.jsonl``.

Aggregation runs into rolling windows of 1h, 24h, and 7d.  Each window is
published as p50 / p95 / p99 for latency, plus totals for tokens and tool
calls, so a consumer can ask "what does p95 latency look like right now"
and "what did it look like over the week" from the same structure::

    {
      "window": "1h",
      "window_start": "2024-05-17T09:00:00Z",
      "task_count": 412,
      "latency_ms": { "p50": 940, "p95": 4180, "p99": 9020 },
      "tokens_in": 1284000,
      "tokens_out": 341200,
      "estimated_cost_usd": 17.44,
      "tool_call_count": 2310,
      "retry_count": 88
    }

Windows are recomputed on write and rolled forward on a fixed cadence;
expired buckets are dropped rather than archived, so the 7d window is the
widest retained view.

Records persist to ``metrics/history.jsonl`` (append-only, one JSON object
per line), separate from ``data/metrics/timeseries.jsonl`` so the raw
per-task stream and the aggregated window stream can be rotated and
compacted independently.

Two consumers are added:

- ``metrics report`` -- prints the current 1h / 24h / 7d windows with
  p50 / p95 / p99 latency, token totals, and estimated cost, and accepts
  ``--window`` and ``--task-type`` filters.
- a dashboard widget showing a sparkline of p95 latency over the retained
  history plus a bar chart of task-type volume.

An alert fires when p95 latency rises more than 50% above its 7-day
baseline.  The baseline is the p95 of the 7d window at the time the
comparison is made; the trigger is ``p95_now > 1.5 * p95_baseline_7d``.
The alert is evaluated per task type as well as globally, and is
rate-limited so a single sustained regression produces one alert rather
than one per evaluation tick.

## TaskMetrics record and ``kb stats`` aggregators

A dedicated ``TaskMetrics`` record carries the per-task numbers that the
aggregators below are defined over::

    {
      "duration_ms": 1284,
      "retry_count": 1,
      "tool_call_count": 6,
      "input_tokens": 3120,
      "output_tokens": 842,
      "success_class": "clean_with_retry"
    }

``success_class`` is one of ``'clean'`` (no retries, terminal on the first
attempt), ``'clean_with_retry'`` (retries were attempted but the task
still reached a terminal state), or ``'recovered'`` (the task failed at
least once and a later attempt produced the accepted result).  It is
derived at write time from ``retry_count`` and the attempt history, and is
never recomputed on read, so a class assigned to a record stays stable
across re-aggregation.

``TaskMetrics`` is persisted to ``data/metrics.parquet`` by a post-task
hook registered in the executor: the hook runs after the task reaches a
terminal state, appends one row per task, and writes through to the
Parquet file.  The hook is best-effort -- a failure to persist does not
change the task's outcome, and the row is retried on the next tick rather
than dropped.  The Parquet file is the columnar source for the aggregators
below; ``logs/metrics.jsonl`` and ``data/metrics/timeseries.jsonl`` remain
the raw append-only streams.

Three aggregators are exposed through ``kb stats``, each taking an
optional ``task_type`` filter and defaulting to all task types::

- ``p50/p95_duration(task_type)`` -- median and 95th-percentile
  ``duration_ms`` over the retained rows,
- ``retry_rate(task_type)`` -- share of rows whose ``retry_count > 0``,
  reported alongside the ``success_class`` breakdown