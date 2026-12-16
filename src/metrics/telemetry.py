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