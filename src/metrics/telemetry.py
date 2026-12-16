Per-task structured telemetry collection, persistence, and aggregation.

Success rate is the only recorded metric and it is saturated at 100.0%, so it
carries zero signal. Every task executed by the system is instrumented with
**raw counters and raw latency samples only** -- no pre-computed rates or
percentiles are ever persisted. Per-task records are appended, one JSON object
per line, to `metrics/tasks.jsonl`:

  * ``task_type``
  * ``duration_ms`` (alias of ``latency_ms``; wall-clock duration of the task,
    one sample per task, full distribution stored, exposing p50/p95/p99)
  * ``queue_wait_ms`` (wall-clock time the task spent waiting in the scheduler
    queue before a worker picked it up; recorded per task so that queueing
    delay can be separated from execution delay)
  * ``step_count`` (int): number of agent steps the task took, counted at write
    time; a raw counter, never normalised into a per-step rate
  * ``p50_latency_ms`` / ``p95_latency_ms`` / ``p99_latency_ms`` (per-task
    percentiles, kept only as a convenience mirror of the raw samples so that
    consumers reading a single line can see the shape of the distribution
    without a query)
  * ``tokens_in`` / ``tokens_out`` (raw token counts, mirrored by
    ``input_token_count`` / ``output_token_count``)
  * ``cost_usd``
  * ``retry_count`` (mirrored by ``retries``)
  * ``tool_call_count``
  * ``verified`` (bool): whether the output checker accepted the task output
  * ``retrieval_hit`` (bool) and ``retrieved_entry_ids`` (the KB entries that
    were actually retrieved and injected into the prompt; a list, empty when
    nothing was retrieved, so that knowledge-hit rate can be derived as the
    share of tasks with a non-empty list)
  * ``outcome``: one of ``completed`` / ``failed`` / ``timeout`` / ``skipped``
  * ``success`` (used by ``success_rate()``)
  * ``soft_failure`` (bool): the task returned ``success`` but hit an empty
    result, took a fallback path, or retried more than twice. Set at write
    time from ``outcome == completed`` AND (``result_empty`` OR
    ``fallback_used`` OR ``retry_count > 2``); it is the only non-binary
    quality signal that does not depend on a verifier pass.
  * ``quality_score``: an integer 1-5 self-rated score produced by a cheap
    verifier pass over the task output; ``0`` means "not scored"
  * ``validation_score``: a float 0.0-1.0 produced by the existing output
    checker; ``None`` means the checker did not run. This is the quality
    dimension that sits alongside the binary ``success`` flag.

Telemetry collector
-------------------
A telemetry collector records, per task, the fields that the success-rate
counter alone never captured: ``duration_ms``, ``step_count``,
``tool_call_count``, ``retry_count``, ``tokens_in`` / ``tokens_out``, and
``retrieved_entry_ids``. Each task appends one JSON object per line to
``metrics/tasks.jsonl``:

  * ``ts`` (ISO-8601 UTC), ``task_id``, ``task_type``
  * ``duration_ms`` (int): wall-clock duration of the task, one raw sample per
    task; the full distribution is kept so p50/p95/p99 can be computed at
    query time rather than pre-baked
  * ``step_count`` (int): raw step counter for the task
  * ``tokens_in`` / ``tokens_out`` (int) and ``cost_usd`` (float): the raw
    token counts plus the cost estimate derived from them at write time
  * ``tool_call_count`` (int)
  * ``retry_count`` (int)
  * ``retrieved_entry_ids`` (list of str): the KB entries actually retrieved,
    empty when the task retrieved nothing
  * ``outcome`` and ``success`` (bool), so that aggregates can be restricted to
    completed tasks without re-reading the rollup

The collector is append-only and never recomputes a rate or a percentile; it
writes raw samples only. It writes in the same transaction as the
``task_metrics`` insert, so the JSONL collector and the SQLite store cannot
diverge.

``src/core/executor.py`` is extended at the completion path: the existing
success-rate counter now emits these fields on completion. The counter keeps
its current increment-on-outcome behaviour and additionally calls the
collector with ``duration_ms``, ``step_count``, ``tool_call_count``,
``retry_count``, the token counts accumulated for the task, and
``retrieved_entry_ids``. No other call site changes; tasks that fail before
completion emit only ``outcome``/``success``.

Per-task telemetry store
------------------------
Every record above is also written to a SQLite table ``task_metrics`` in
``metrics/telemetry.db``, which is the store the dashboard and the report
command read from. One row per task, inserted in the same transaction as the
JSONL append so the two stores cannot diverge:

  * ``task_type`` TEXT NOT NULL
  * ``duration_ms`` INTEGER NOT NULL
  * ``step_count`` INTEGER NOT NULL
  * ``p50_latency_ms`` REAL, ``p95_latency_ms`` REAL -- maintained by a
    rolling window over the most recent N samples per ``task_type``
    (default N = 500, ring-buffered in ``task_metrics_window``); the window is
    recomputed on insert, so a single row carries the percentiles that were
    current at the time the task ran
  * ``token_in`` INTEGER NOT NULL, ``token_out`` INTEGER NOT NULL
  * ``cost_usd`` REAL NOT NULL
  * ``retry_count`` INTEGER NOT NULL
  * ``tool_call_count`` INTEGER NOT NULL
  * ``retrieved_entry_ids`` TEXT NOT NULL -- the list serialised as JSON, so
    that the knowledge-hit rate is a plain ``retrieved_entry_ids != '[]'``
    predicate
  * ``outcome`` TEXT NOT NULL, ``success`` INTEGER NOT NULL
  * ``ts`` TEXT NOT NULL, indexed for windowed queries

Reporting
---------
``report --window 7d`` reads the trailing window of records (default 7 days,
selected on ``ts``) and prints one row per ``task_type``:

  * p50 and p95 of ``duration_ms``, computed at query time from the raw
    samples in the window
  * average ``retry_count``
  * knowledge-hit rate: the share of tasks in the window whose
    ``retrieved_entry_ids`` is non-empty

The command computes everything from raw samples and never reads a
pre-computed rate or percentile; ``--window`` accepts any duration suffix
(``h``/``d``) and defaults to ``7d``.