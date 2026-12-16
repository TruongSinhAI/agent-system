Task telemetry: per-task metrics, emitted as JSON lines and rolled up daily.

Replaces the old binary success/failure counter with a graded outcome record.
Every completed task appends exactly one JSON line to the per-day shard
``data/telemetry/daily_<date>.jsonl`` (override with ``$TASK_TELEMETRY_DAILY_PATH``),
where ``<date>`` is the UTC date of ``finished_at``::

    {
      "schema_version": 12,
      "task_id": "task-0187",
      "task_type": "refactor",
      "started_at": "2024-05-17T09:12:43.228090Z",
      "finished_at": "2024-05-17T09:12:44.512310Z",
      "outcome": "success_degraded",
      "retry_count": 1,
      "duration_ms": 1284,
      "tool_call_count": 6,
      "tokens_used": 3962,
      "cost_usd": 0.0141,
      "quality_score": 0.79,
      "p50_ms_at_write": 640,
      "recovered_from": "SchemaValidationError: missing field 'steps_expected'"
    }

``outcome`` is the graded label and takes exactly one of ``success``,
``success_degraded``, ``partial`` or ``failure``; it is written at the same point as
``retry_count`` and is never inferred from it after the fact.  ``duration_ms``,
``tokens_used``, ``retry_count`` and ``tool_call_count`` are required on every row —
a row missing any of the four is rejected at write time rather than defaulted.
``retry_count`` counts only the retries, not the first execution, so a clean run is
``0`` and a task that recovered from a failed attempt is ``1`` or more; the total
number of executions is ``retry_count + 1``.  ``duration_ms`` is the wall-clock span
between ``started_at`` and ``finished_at`` read from the same clock.
``tool_call_count`` is the number of tool invocations the task issued, one per