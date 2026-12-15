Per-task structured telemetry collection, persistence, and aggregation.

Every task executed by the system is instrumented with **raw counters and raw
latency samples only** -- no pre-computed rates or percentiles are ever
persisted:

  * ``task_type``
  * ``duration_ms`` (alias of ``latency_ms``; wall-clock duration of the task,
    one sample per task)
  * ``p50_latency_ms`` / ``p95_latency_ms`` (per-task percentiles, kept only as
    a convenience mirror of the single raw sample so that consumers reading a
    single line can see the shape of the distribution without a query)
  * ``tokens_in`` / ``tokens_out`` (raw token counts, mirrored by
    ``input_token_count`` / ``output_token_count``)
  * ``cost_usd``
  * ``retry_count`` (mirrored by ``retries``)
  * ``tool_call_count``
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

  * **latency** -- ``duration_ms`` / ``latency_ms`` raw samples, from which
    p50/p95 are derived per task type (never stored as aggregates)
  * **retries** -- ``retry_count`` / ``retries``, from which ``retry_rate`` is
    derived
  * **quality** -- ``quality_score`` (1-5, self-rated) and ``validation_score``
    (0.0-1.0, from the existing output checker), from which the quality
    distribution and the mean validation score are derived

``first_pass_rate`` is the rate of tasks that succeeded with
``retry_count == 0``; it is the strictest quality-adjusted success signal and
is reported next to ``success_rate`` so that a high success rate backed by
heavy retrying is visible.

Near-miss instrumentation
-------------------------
Alongside the success/failure counters every record also carries the raw
near-miss signals:

  * ``retries`` (mirrors ``retry_count``)
  * ``latency_ms`` (mirrors ``duration_ms``)
  * ``token_cost`` (mirrors ``cost_usd``)
  * ``tool_errors_recovered``: the number of tool errors that were swallowed
    and recovered from rather than propagated
  * ``output_truncated`` (bool): whether the task output was cut short

A task counts as a **near-miss** when any of the following holds (the
``NEAR_MISS`` rule, implemented by ``TaskRecord.is_near_miss()``):

  1. ``retries >= 1``
  2. ``latency_ms`` exceeds ``NEAR_MISS_LATENCY_MULTIPLIER`` (3x) of the
     30-day p95 latency for that ``task_type``
  3. at least one tool error was swallowed and recovered
     (``tool_errors_recovered >= 1``)

The 30-day p95 baseline is computed per ``task_type`` from the buffered raw
latency samples (``LATENCY_BASELINE_DAYS``) and is never persisted; only the
boolean verdict and the reasons are. Near-miss records are persisted to::

    metrics/near_misses.jsonl

and the daily summary report carries a ``near_miss_rate`` field (near-misses
divided by ``tasks_attempted`` for that day).

Counters
--------
Each record contributes to exactly one of the following raw counters:

    tasks_attempted, tasks_completed, tasks_failed,
    tasks_retried,   tasks_timeout,   tasks_skipped

``tasks_attempted`` is the denominator for every rate in the system; it is
incremented once per record, so ``sum(attempted) >= sum(completed + failed +
timeout + skipped)`` whenever a task is still in flight.

Rates (success rate, failure rate, retry rate, first-pass rate, ...) and
latency percentiles (p50/p95/p99) are **never stored** as aggregates. They are
derived at query time by ``MetricsCollector.summarise()`` and
``MetricsCollector.summary()`` from the buffered raw records and are always
reported together with their denominator (``tasks_attempted``) so consumers can
judge the statistical weight of a rate.

Storage
-------
Records are buffered in memory and flushed to a single append-only JSONL file::

    metrics/daily.jsonl

Each line is a single JSON object holding the raw record fields listed above
(``latency_ms`` is stored as a raw sample, never as a percentile). Only the
most recent ``RETENTION_DAYS`` (90) daily records are kept; older records are
pruned on every ``flush()`` / ``prune()`` call.

Performance telemetry
---------------------
A second, purpose-built telemetry layer sits alongside the daily record stream
and persists one line per task into::

    metrics/telemetry.jsonl

Each telemetry line carries the per-task performance fields only:

  * ``latency_p50`` / ``latency_p95`` / ``latency_p99`` (ms)
  * ``token_in`` / ``token_out``

Per-task record stream
----------------------
The task runner itself is instrumented to emit one record per task into::

    metrics/tasks.jsonl

This is the authoritative per-task stream; the daily and telemetry files above
are derived from it. Each line is a single JSON object with the following
fields:

  * ``task_id`` -- stable identifier for the task instance
  * ``task_type`` -- the runner's task-type label, the grouping key for every
    per-type aggregate
  * ``started_at`` -- ISO-8601 start timestamp (UTC)
  * ``duration_ms`` -- raw wall-clock duration sample for the task
  * ``p50_duration_ms`` / ``p95_duration_ms`` -- rolling p50/p95 duration for
    the task's ``task_type``, maintained by the runner from a bounded window of
    recent raw samples; these are convenience mirrors, not the source of truth
  * ``token_in`` / ``token_out`` -- raw token counts for the task
  * ``estimated_cost_usd`` -- cost estimate derived from the token counts and
    the current per-model pricing table
  * ``retry_count`` -- number of retries consumed by the task
  * ``tool_call_count`` -- number of tool invocations made by the task
  * ``verification_passed`` (bool) -- whether the output checker accepted the
    task output

Like the daily stream, this file is append-only and stores raw samples only;
percentiles and rates are recomputed at read time.

Six-axis telemetry record
-------------------------
The binary success/failure flag is widened into a six-axis per-task telemetry
record so that a task's behaviour can be characterised rather than merely
scored. Each axis is captured raw, per task, and is appended to
``metrics/tasks.jsonl`` alongside the fields above:

  1. ``status`` -- the terminal state of the task, one of ``ok`` /
     ``error`` / ``timeout`` / ``skipped``; this replaces the bare boolean for
     reporting purposes while ``success`` is retained as a derived mirror
     (``status == "ok"``)
  2

Per-task-type breakdown
-----------------------
The aggregate metrics above collapse every task type into a single set of
counters and percentiles, which hides the fact that a healthy global success
rate can coexist with one task type that is slow and unreliable. The collector
therefore also emits a **per-task-type breakdown**, bucketed by hour, into::

    metrics/by_type.jsonl

Each line is a single JSON object with an hour bucket and one row per
``task_type`` observed in that bucket:

  * ``hour`` -- ISO-8601 hour bucket (UTC, ``YYYY-MM-DDTHH:00: