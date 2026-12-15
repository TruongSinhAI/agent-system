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

Consumers are added:

- ``metrics report`` -- prints the current 1h / 24h / 7d windows with
  p50 / p95 / p99 latency, token totals, and estimated cost, and accepts
  ``--window`` and ``--task-type`` filters.
- ``metrics report --window 7d`` -- the same report pinned to the 7d
  window, which is the widest retained view, so a week-long comparison can
  be printed without also materialising the 1h and 24h windows.  It takes
  the same ``--task-type`` filter and reads the window stream rather than
  re-scanning ``logs/metrics.jsonl``.
- a dashboard widget showing a sparkline of p95 latency over the retained
  history plus a bar chart of task-type volume.

The dashboard widget renders four panels, all fed from the same window and
daily-rollup structures so no panel re-reads the raw per-task stream:

1. success rate split by verified / unverified -- the share of terminal
   tasks whose ``verification_signal.result`` is ``pass`` versus those that
   reached a terminal state without a passing signal (``outcome`` such as
   ``unverified_success``), reported per task type and globally;
2. p50 / p95 task duration per ``task_type`` -- median and 95th-percentile
   ``duration_ms`` grouped by task type, so a slow task class is visible
   without being averaged away by the fast ones;
3. token or cost per task per type -- ``tokens_in`` / ``tokens_out`` or
   ``estimated_cost_usd`` normalised per task and grouped by ``task_type``,

## Saturation-aware metrics layer

Success rate is pinned at 100.0% across every task class, so it carries no
discriminating information and is not used as a signal.  The saturation-
aware layer records, per task: ``latency_ms``, ``token_cost`` (the
``estimated_cost_usd`` value for that task, renamed into the saturation
schema), ``retry_count``, ``tool_call_count``, and a ``near_miss`` boolean.

``near_miss`` is true when any of the following holds for the task:

- it succeeded but required ``>= 1`` retry,
- its ``latency_ms`` exceeded the p95 latency for its ``task_class``, or
- its returned result needed post-hoc normalization before it could be
  accepted.

Four aggregates are exposed, all per ``task_class``::

    {
      "task_class": "refactor",
      "latency_ms": { "p50": 940, "p95": 4180, "p99": 9020 },
      "cost_per_task_usd": 0.0423,
      "retry_rate": 0.071,
      "near_miss_rate": 0.048
    }

``retry_rate`` is the share