Per-task structured telemetry collection, persistence, and aggregation.

The binary success/fail counter is replaced by a per-task telemetry record.
Every task executed by the system is instrumented with **raw counters and raw
latency samples only** -- no pre-computed rates or percentiles are ever
persisted. Per-task records are appended, one JSON object per line, to
`metrics/run_log.jsonl`:

  * ``task_id``
  * ``ts`` (ISO-8601 UTC) -- completion timestamp of the task
  * ``task_type``
  * ``status``: one of ``completed`` / ``failed`` / ``timeout`` / ``skipped``;
    the raw outcome string, never folded into a boolean pass/fail flag
  * ``duration_ms`` (wall-clock duration of the task, one sample per task, full
    distribution stored, exposing p50/p95/p99)
  * ``latency_ms`` -- the same wall-clock sample recorded under the collector's
    own field name; it is a duplicate of ``duration_ms``, not a second sample
  * ``p50`` / ``p95`` contribution: the per-task contribution of this sample to
    the p50 and p95 buckets of the current window, kept so that a consumer
    reading a single line can see which percentile band the sample falls in
    without a query
  * ``tokens_in`` / ``tokens_out`` (raw token counts)
  * ``tool_calls`` (raw tool-call counter)
  * ``retries`` (raw retry counter)
  * ``manual_interventions`` (int): raw counter of human interventions taken
    against the task -- corrections, re-issues, or takeovers -- counted at
    write time and never folded into ``retries``
  * ``self_reported_confidence`` (float 0.0-1.0): the agent's own confidence in
    its output, recorded verbatim; it is a self-report, not a verifier result,
    and is never averaged into a quality score

Task result record
------------------
The task result record is extended beyond a boolean success flag. In addition
to ``success`` (bool), every task appends one JSON object per line to
``metrics/tasks.jsonl`` carrying the following raw fields:

  * ``duration_ms`` -- wall-clock duration of the task, one raw sample per task
  * ``token_cost`` -- raw token cost for the task, in the same raw form as the
    cost dimension above
  * ``tool_calls_count`` -- raw tool-call counter for the task
  * ``retries`` -- raw retry counter for the task
  * ``cache_hit`` (bool) -- whether the task was served from cache
  * ``output_bytes`` (int) -- raw size of the task output

A derived ``quality_score`` (float 0.0-1.0) is computed at write time from a
**pluggable scorer list**. The default scorers are ``schema_valid``,
``non_empty_output``, ``no_truncation``, and ``no_retry``; each scorer returns a
pass/fail verdict for the task and the score is

Telemetry collector
-------------------
A per-task telemetry collector records, for every task, the raw fields
``duration_ms``, ``token_in``, ``token_out``, ``tool_calls``, ``retry_count``,
and ``cost_estimate``, and flushes them to ``metrics/runs.jsonl``. The collector
buffers records in memory and flushes on task completion, on process exit, and
at most once per flush interval, so that a crash loses at most one interval of
samples. ``cost_estimate`` is stored as a raw currency-denominated value derived
from the recorded token counts and the active pricing table; it is never
normalized, averaged, or folded into any other field at write time. All
aggregation -- percentiles, per-task cost, distributions -- is performed by the
readers below over the raw lines, never by the collector.

The collector is extended beyond the binary success/failure counter to record,
per task: ``latency_ms`` (the wall-clock sample), token and cost spend
(``token_in`` / ``token_out`` / ``cost_estimate``), ``retry_count``,
``tool_call_count``, and a **self-assessed** ``quality_score`` in the range
0.0-1.0. The self-assessed ``quality_score`` is written by the agent at task
completion and is stored verbatim alongside the scorer-derived score; it is a
self-report, is never substituted for the scorer verdict, and is never averaged
into a rollup field without its own name.

Daily rollup
------------
Raw lines are aggregated into a daily rollup written to
``data/metrics/daily/YYYY-MM-DD.json``, one file per UTC day, keyed by the
``ts`` of each record. The rollup carries, per ``task_type``:

  * the raw ``latency_ms`` sample count and the full sorted sample list, so that
    p50/p95 and the median can be recomputed by any reader
  * total token spend and total ``cost_estimate`` for the day
  * total ``retry_count`` and total ``tool_call_count`` for the day
  * the count of tasks and the count of tasks whose self-assessed
    ``quality_score`` was recorded

The rollup stores sums and raw sample lists only; no percentile, rate, or
average is pre-computed into it. Rollups are written at day boundary and on
process exit, and are overwritten idempotently for the same date.

CLI: ``kb stats``
-----------------
``kb stats --window 7d`` reads ``metrics/runs.jsonl``, restricts to records
whose ``ts`` falls inside the trailing window, and prints:

  * p50 and p95 latency, computed over the raw ``duration_ms`` samples
  * cost per task, computed as total ``cost_estimate`` over the number of tasks
    in the window
  * the tool-call distribution, as raw per-task ``tool_calls`` counts bucketed
    by count
  * the top-10 slowest task signatures, ranked by ``duration_ms``, where a
    signature is the ``task_type`` plus its argument-shape key

The window is a raw slice of the log; no percentile, rate, or average is
persisted by the command.

CLI: ``kb regress``
-------------------
``kb regress --threshold 1.2`` compares the current window against the
immediately prior window of equal length and exits non-zero when p95 latency or
cost per task rises by more than 20% versus the prior window. The threshold is
a raw multiplicative ratio applied to the two window aggregates; a ratio of
``1.2`` therefore trips on any increase above 20%. The command prints the
current and prior p95 latency and cost per task alongside the observed ratios,
and writes nothing to ``metrics/runs.jsonl``.

CLI: ``metrics report --days 7``
--------------------------------
``metrics report --days 7`` reads the last seven daily rollups from
``data/metrics/daily/`` and prints, grouped by ``task_type``: