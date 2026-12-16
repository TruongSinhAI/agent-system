Per-task structured telemetry collection, persistence, and aggregation.

The binary success/fail counter is replaced by a per-task telemetry record.
Every task executed by the system is instrumented with **raw counters and raw
latency samples only** -- no pre-computed rates or percentiles are ever
persisted. The per-task metric record is extended from
``{success: bool}`` to
``{success, duration_ms, tokens_in, tokens_out, retry_count, tool_calls, fallback_used, quality_score}``;
the fields below are the raw form of that record. Per-task records are
appended, one JSON object per line, to `metrics/run_log.jsonl`:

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
  * ``retry_count`` (raw retry counter)
  * ``fallback_used`` (bool) -- whether the task fell back to an alternate
    path, recorded verbatim and never folded into ``retry_count``
  * ``quality_score`` (float 0.0-1.0) -- the scorer-derived score for the task,
    stored alongside the self-reported confidence and never averaged into it
  * ``manual_interventions`` (int): raw counter of human interventions taken
    against the task -- corrections, re-issues, or takeovers -- counted at
    write time and never folded into ``retry_count``
  * ``self_reported_confidence`` (float 0.0-1.0): the agent's own confidence in
    its output, recorded verbatim; it is a self-report, not a verifier result,
    and is never averaged into a quality score

Task result record
------------------
The task result record is extended beyond a boolean success flag. In addition
to ``success`` (bool), every task appends one JSON object per line to
``metrics/tasks.jsonl`` carrying the following raw fields:

  * ``duration_ms`` -- wall-clock duration of the task, one raw sample per task
  * ``tokens_in`` / ``tokens_out`` -- raw token counts for the task
  * ``token_cost`` -- raw token cost for the task, in the same raw form as the
    cost dimension above
  * ``tool_calls`` -- raw tool-call counter for the task
  * ``retry_count`` -- raw retry counter for the task
  * ``fallback_used`` (bool) -- whether the task used a fallback path
  * ``quality_score`` (float 0.0-1.0) -- the scorer-derived score for the task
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
read