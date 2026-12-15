Per-task structured telemetry collection, persistence, and aggregation.

Success rate is the only recorded metric and it is saturated at 100.0%, so it
carries zero signal. Every task executed by the system is instrumented with
**raw counters and raw latency samples only** -- no pre-computed rates or
percentiles are ever persisted. Per-task records are appended, one JSON object
per line, to `metrics/daily.jsonl`:

  * ``task_type``
  * ``duration_ms`` (alias of ``latency_ms``; wall-clock duration of the task,
    one sample per task, full distribution stored, exposing p50/p95/p99)
  * ``queue_wait_ms`` (wall-clock time the task spent waiting in the scheduler
    queue before a worker picked it up; recorded per task so that queueing
    delay can be separated from execution delay)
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
  * ``retrieval_hit`` (bool) and ``kb_entry_ids`` (the KB entries that were
    actually retrieved and injected into the prompt)
  * ``outcome``: one of ``completed`` / ``failed`` / ``timeout`` / ``skipped``
  * ``success`` (used by ``success_rate()``)
  * ``quality_score``: an integer 1-5 self-rated score produced by a cheap
    verifier pass over the task output; ``0`` means "not scored"
  * ``validation_score``: a float 0.0-1.0 produced by the existing output
    checker; ``None`` means the checker did not run. This is the quality
    dimension that sits alongside the binary ``success`` flag.

Quality and latency dimensions
------------------------------
``success`` alone is a binary signal: it says whether a task finished, not how
long it took or how good the output was. The record therefore carries three
extra dimensions that are collected per task and aggregated at query time:

  * **latency** -- ``duration_ms`` / ``latency_ms`` plus ``queue_wait_ms``,
    aggregated per ``task_type`` into p50 / p95 / p99 so that tail behaviour is
    visible instead of an average that hides it.
  * **cost** -- ``cost_usd`` per task, aggregated into cost-per-task
    (total cost / completed tasks) per ``task_type`` and per day.
  * **quality** -- ``quality_score`` and ``validation_score`` alongside the
    binary ``success`` flag.

Daily rollup table
------------------
The raw per-task rows in ``metrics/daily.jsonl`` are rolled up once per day into
a daily rollup table keyed by ``(day, task_type)``. Each rollup row persists:

  * ``tasks`` -- total tasks executed for that type on that day
  * ``completed`` / ``failed`` / ``timeout`` / ``skipped`` -- outcome counts
  * ``success_rate`` -- completed / tasks (derived, stored for convenience)
  * ``p50_latency_ms`` / ``p95_latency_ms`` / ``p99_latency_ms`` -- latency
    percentiles computed from the raw ``duration_ms`` samples
  * ``p95_queue_wait_ms`` -- tail queueing delay for the same day
  * ``total_cost_usd`` -- sum of ``cost_usd``
  * ``cost_per_task`` -- ``total_cost_usd`` / ``completed``
  * ``total_tokens_in`` / ``total_tokens_out``
  * ``total_tool_calls`` / ``total_retries``

The rollup is append-only and idempotent per ``(day, task_type)``: re-running
the rollup for a day replaces that day's rows rather than duplicating them, so
backfills are safe. Raw per-task rows are retained for the rollup window and
are never the source of the daily report once a rollup exists.

CLI: ``metrics report --window 7d``
-----------------------------------
``metrics report --window 7d`` reads the daily rollup table for the requested
window (default: the last 7 days, ending yesterday) and prints:

  * ``p50 latency`` / ``p95 latency`` / ``p99 latency`` -- the p50, p95 and p99
    of ``duration_ms`` across all task types in the window
  * ``token cost per task_type`` -- ``total_cost_usd`` and
    ``total_tokens_in`` / ``total_tokens_out`` broken down by ``task_type``,
    with cost-per-task for each type
  * ``top-10 slowest task types`` -- the ten ``task_type`` values with the
    highest ``p95_latency_ms``, each with its p95, task count, and
    cost-per-task
  * ``tasks`` -- total tasks executed in the window
  * ``total cost`` -- sum of ``total_cost_usd``
  * ``cost delta vs. prior window`` -- the change in total cost against the
    preceding window of equal length, signed and expressed both absolutely and
    as a percentage; printed as ``n/a`` when no prior-window rollup exists

``--window`` accepts ``Nd`` (e.g. ``7d``) to print N consecutive days and
``--day YYYY-MM-DD`` to report on a single specific day. Exit status is
non-zero if the rollup for any day in the window is missing, so the command is
usable as a scheduled check that the rollup job ran.