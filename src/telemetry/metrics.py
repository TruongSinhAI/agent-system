Task telemetry: per-task metrics, emitted as JSON lines and rolled up daily.

Replaces the old binary success/failure counter with structured collection.
Every completed task appends exactly one JSON line to
``data/metrics.jsonl`` (override with ``$TASK_METRICS_PATH``) and is
persisted to the per-day shard ``metrics/daily/<date>.jsonl``, where
``<date>`` is the UTC date of ``finished_at`` (override with
``$TASK_METRICS_DAILY_PATH``)::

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
outcome label it now carries ``duration_ms``, ``prompt_tokens``,
``completion_tokens``, ``tool_call_count``, ``retry_count``, ``cache_hit``
and the ``degraded`` flag, so that "did it work", "how long did it take",
"what did it cost" and "how much machinery did it burn" are all answerable
from one row.  ``prompt_tokens`` and ``completion_tokens`` are the canonical
names; ``tokens_in`` / ``tokens_out`` are retained as aliases for existing
readers, and ``tool_call_count`` aliases ``tool_calls`` /
``tool_calls_count``.  ``degraded`` is true when the task completed but only
via a fallback path — a retry, a partial verification, or a judge override —
and is set at the same point as ``outcome_detail``.  All seven new fields are
copied from values already computed during the task; none is re-derived at
write time.

Timing is captured as two timestamps, ``started_at`` and ``finished_at``
(both UTC, ISO-8601), with ``latency_ms`` derived as