Task telemetry: per-task metrics, emitted as JSON lines and rolled up daily.

Replaces the old binary success/failure counter with structured collection.
Every completed task appends exactly one JSON line to
``data/metrics.jsonl`` (override with ``$TASK_METRICS_PATH``), is persisted to
the per-day shard ``metrics/daily/<date>.jsonl``, where ``<date>`` is the UTC
date of ``finished_at`` (override with ``$TASK_METRICS_DAILY_PATH``), and is
folded into the long-lived columnar history ``metrics/history.parquet``
(override with ``$TASK_METRICS_HISTORY``)::

    {
      "schema_version": 5,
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
      "cost_usd": 0.0418,
      "outcome": "unverified_success",
      "outcome_detail": "degraded_retry",
      "status": "success",
      "retry_count": 1,
      "self_correction_count": 2,
      "human_intervention_flag": false,
      "tool_calls": 6,
      "tool_call_count": 6,
      "tool_calls_count": 6,
      "cache_hit": false,
      "degraded": false,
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
outcome label it now carries ``latency_ms``, ``prompt_tokens``,
``completion_tokens``, ``tool_call_count``, ``retry_count``,
``self_correction_count``, ``human_intervention_flag``, ``cache_hit`` and the
``degraded`` flag, so that "did it work", "how long did it take", "what did it
cost", "how much machinery did it burn" and "how much of it needed fixing or a
person" are all answerable from one row.  ``prompt_tokens`` and
``completion_tokens`` are the canonical names; ``tokens_in`` / ``tokens_out``
are retained as aliases for existing readers, and ``tool_call_count`` aliases
``tool_calls`` / ``tool_calls_count``.  ``cost_usd`` aliases
``estimated_cost_usd``.  ``degraded`` is true when the task completed but only
via a fallback path — a retry, a partial verification, or a judge override —
and is set at the same point as ``outcome_detail``.  ``self_correction_count``
counts in-task corrections that never surfaced as a task-level retry (re-parsed
output, re-issued tool call with amended arguments, a rewritten patch before
commit); it is incremented by the same call sites that emit a retry event but
only when the retry is absorbed inside the task.  ``human_intervention_flag``
is a boolean set when the task pauses for, or is resumed by, a person — an
approval prompt, a manual override of a verification verdict, or a hand-edit of
the produced artifact.  All nine new fields are copied from values already
computed during the task; none is re-derived at write time.

Timing is captured as two timestamps, ``started_at`` and ``finished_at``
(both UTC, ISO-8601), with ``latency_ms`` derived as

    latency_ms = (finished_at - started_at).total_seconds() * 1000

``duration_ms`` is kept as an alias of ``latency_ms`` for readers that have
not migrated.  The two timestamps are the source of truth: percentiles are
computed over ``latency_ms``, never over a pre-rounded duration.

Measured dimensions
-------------------

The schema is no longer a success/failure counter.  It carries six
independent dimensions, each aggregated per ``task_type``:

1. **Latency.**  ``latency_ms`` per task, rolled up to p50, p95 and p99 per
   ``task_type`` per window.  Percentiles use the nearest-rank method over
   the sorted sample; a window with fewer than 20 tasks of a given type
   reports p95/p99 as ``null`` rather than a misleading low-rank estimate.
2. **Token cost.**  ``estimated_cost_usd`` per task, with
   ``prompt_tokens`` / ``completion_tokens`` retained for cost reconciliation.
   Rolled up as mean cost per task and mean cost per task type.
3. **Tool calls.**  ``tool_call_count`` per task, rolled up as mean and p95
   per task type.
4. **Retries.**  ``retry_count`` per task, rolled up as mean retries per task
   and the share of tasks with ``retry_count > 0``.
5. **Self-corrections.**  ``self_correction_count`` per task, rolled up as mean
   corrections per task and the share of tasks with
   ``self_correction_count > 0``.
6. **Human intervention.**  ``human_intervention_flag`` per task, rolled up as
   the share of tasks that required a person.

All six are read out of the same JSON line; no dimension requires a second
pass over the record or a join to another store.

Derived signals
---------------

Three signals are computed from the recorded dimensions rather than observed
directly.  p50 and p95 latency per ``task_type`` are the headline latency
figures and are published by every rollup path.  Cost per task is
``estimated_cost_usd`` normalised per completed task and per ``task_type``.
``silent_failure_risk`` scores how likely a task that reported success is
actually wrong, as a weighted sum of three boolean predicates over the row::

    silent_failure_risk =
        0.40 * (retry_count > 0)
      + 0.35 * (tool_call_count > 5)
      + 0.25 * (latency_ms > 3 * median_latency_ms[task_type])

The median is taken over the same ``task_type`` and window as the rollup, so
the third term is window-relative; the score is clamped to ``[0