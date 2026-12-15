Task telemetry: per-task metrics, emitted as JSON lines and rolled up daily.

Replaces the old binary success/failure counter with structured collection.
Every completed task appends exactly one JSON line to
``logs/metrics.jsonl`` (override with ``$TASK_METRICS_PATH``)::

    {
      "schema_version": 4,
      "task_id": "task-0187",
      "task_type": "refactor",
      "started_at": "2024-05-17T09:12:43.228090Z",
      "finished_at": "2024-05-17T09:12:44.512310Z",
      "latency_ms": 1284,
      "duration_ms": 1284,
      "prompt_tokens": 3120,
      "completion_tokens": 842,
      "tokens_in": 3120,
      "tokens_out": 842,
      "estimated_cost_usd": 0.0418,
      "outcome": "unverified_success",
      "outcome_detail": "degraded_retry",
      "status": "success",
      "retry_count": 1,
      "tool_calls": 6,
      "tool_call_count": 6,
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

The record is deliberately wider than the old boolean.  Alongside the
outcome label it now carries ``duration_ms``, ``prompt_tokens``,
``completion_tokens``, ``tool_call_count``, ``retry_count`` and
``cache_hit``, so that "did it work", "how long did it take", "what did it
cost" and "how much machinery did it burn" are all answerable from one row.
``prompt_tokens`` and ``completion_tokens`` are the canonical names;
``tokens_in`` / ``tokens_out`` are retained as aliases for existing readers,
and ``tool_call_count`` aliases ``tool_calls`` / ``tool_calls_count``.  All
six new fields are copied from values already computed during the task; none
is re-derived at write time.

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
``logs/metrics.jsonl`` envelope::

    {
      "ts": "2024-05-17T09:12:44.512310Z",
      "task_id": "task-0187",
      "task_type": "refactor",
      "duration_ms": 1284,
      "prompt_tokens": 3120,
      "completion_tokens": 842,
      "token_in": 3120,
      "token_out": 842,
      "token_cost": 0.0418,
      "tool_call_count": 6,
      "tool_calls": 6,
      "retry_count": 1,
      "cache_hit": false,
      "outcome": "unverified_success",
      "first_attempt": false
    }

Field notes:

* ``ts`` — the task's ``

## Rolling rollup

The collector's per-task rows are folded by the rollup writer into
``metrics/rollup.jsonl`` (override with ``$TASK_ROLLUP_PATH``).  One line is
appended per window per bucket, so a given run produces two rows: a
``24h`` row and a ``7d`` row.  Windows are rolling, not calendar-aligned —
each row covers the half-open interval ``(now - window, now]`` evaluated at
write time, and rows are superseded rather than merged, so the newest line
for a window is the only one that should be read.

    {
      "window": "24h",
      "generated_at": "2024-05-17T10:00:00Z",
      "task_count": 214,
      "success_rate": 0.9813,
      "retry_rate": 0.1121,
      "cache_hit_rate": 0.3318,
      "duration_ms": {
        "p50": 940,
        "p95": 4120,
        "max": 18300,
        "median_7d": 1180
      },
      "tokens": {
        "in": 684210,
        "out": 172940,
        "per_task_in": 3197,
        "per_task_out": 808
      },
      "tool_calls": {
        "total": 1306,
        "per_task": 6.1
      },
      "token_cost": {
        "total": 9.0412,
        "per_task": 0.0422
      }
    }

Percentiles are computed over ``duration_ms`` of every row inside the window
with linear interpolation; windows with fewer than five tasks still emit a
row but mark ``duration_ms.p95`` as ``null`` rather than reporting a
percentile of a handful of samples.  ``median_7d`` is carried on both rows so
that the slow-tail check below can compare a 24h p95 against the 7-day
median without a second read.

## `status --telemetry`

The rollup is exposed on the CLI as ``status --telemetry``, which prints the
current ``24h`` and ``7d`` rows side by side and exits non-zero if the rollup
file is missing or older than one rollup interval.  ``--telemetry json``
emits both rows verbatim for scripting; ``--telemetry window=7d`` narrows the
output to a single window.  The flag reads only ``metrics/rollup.jsonl`` and
never replays ``logs/telemetry.jsonl``, so it stays cheap on long-lived logs.

## `TaskHealthWidget`

