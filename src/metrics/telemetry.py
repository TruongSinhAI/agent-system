"""Per-task structured telemetry collection, persistence, and aggregation.

Every task executed by the system is instrumented with **raw counters only** --
no pre-computed rates are ever persisted:

  * ``task_type``
  * ``input_token_count`` / ``output_token_count``
  * ``wall_clock_duration_ms``
  * ``tool_call_count``
  * ``retry_count``
  * ``retrieval_hit`` (bool) and ``kb_entry_ids`` (the KB entries that were
    actually retrieved and injected into the prompt)
  * ``outcome``: one of ``completed`` / ``failed`` / ``timeout`` / ``skipped``
  * ``success`` and ``cost_usd`` (used by ``cost_per_success()``)

Counters
--------
Each record contributes to exactly one of the following raw counters:

    tasks_attempted, tasks_completed, tasks_failed,
    tasks_retried,   tasks_timeout,   tasks_skipped

``tasks_attempted`` is the denominator for every rate in the system; it is
incremented once per record, so ``sum(attempted) >= sum(completed + failed +
timeout + skipped)`` whenever a task is still in flight.

Rates (success rate, failure rate, ...) are **never stored**. They are derived
at query time by ``CounterSet.success_rate()`` and are always reported
together with their denominator (``tasks_attempted``) so consumers can judge
the statistical weight of a rate.

Storage
-------
Records are buffered in memory and flushed to append-only Parquet files laid
out as a date-partitioned dataset::

    metrics/telemetry/date=2024-05-17/telemetry-<uuid>.parquet

Only the most recent ``RETENTION_DAYS`` (90) partitions are kept; older
partitions are pruned on every ``flush()`` / ``prune()`` call.

Daily rollup
------------
Every ``flush()`` also appends one JSON object per affected day to
``data/metrics/daily.jsonl``::

    {"date": "2024-05-17", "tasks_attempted": 412, "tasks_completed": 409,
     "tasks_failed": 2, "tasks_retried": 7, "tasks_timeout": 1,
