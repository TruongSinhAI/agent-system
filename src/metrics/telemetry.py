Per-task structured telemetry collection, persistence, and aggregation.

Success rate is the only recorded metric and it is saturated at 100.0%, so it
carries zero signal. Every task executed by the system is instrumented with
**raw counters and raw latency samples only** -- no pre-computed rates or
percentiles are ever persisted. Per-task records are appended, one JSON object
per line, to `metrics/runs.jsonl` (with the same records mirrored into
`metrics/tasks.jsonl` and into `metrics/telemetry.jsonl`):

  * ``task_id``
  * ``started_at`` (ISO-8601 UTC; alias of ``ts``) -- wall-clock start of the
    task, so that duration and queueing delay can be placed on a timeline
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
    ``input_token_count`` / ``output_token_count``) and ``tokens_used`` (int;
    alias of ``tokens_in + tokens_out``, the single raw token figure the
    efficiency views aggregate over)
  * ``cost_usd``
  * ``retries`` / ``retry_count`` (raw retry counter)
  * ``self_correction_count`` (int): raw counter of in-task self-corrections --
    edits, re-plans, or re-issued tool calls made by the agent against its own
    prior output without an external retry; counted at write time and never
    folded into ``retry_count``
  * ``tool_calls`` / ``tool_call_count`` (raw tool-call counter)
  * ``complexity_score`` (int 1-5): derived at write time from the task's
    ``step_count`` and its tool diversity (the number of distinct tools
    invoked), bucketed into five levels; a raw derived score, never averaged
    into a per-step rate
  * ``verified`` (bool): whether the output checker accepted the task output
  * ``retrieval_hit`` (bool) and ``retrieved_entry_ids`` (the KB entries that
    were actually retrieved and injected into the prompt; a list, empty when
    nothing was retrieved, so that knowledge-hit rate can be derived as the
    share of tasks with a non-empty list)
  * ``outcome``: one of ``completed`` / ``failed`` / ``timeout`` / ``skipped``
  * ``success`` (bool; used by ``success_rate()``)
  * ``soft_failure`` (bool): the task returned ``success`` but hit an empty
    result, took a fallback path, or retried more than twice. Set at write
    time from ``outcome == completed`` AND (``result_empty`` OR
    ``fallback_used`` OR ``retry_count > 2``); it is the only non-binary
    quality signal that does not depend on a verifier pass.
  * ``quality_score`` (float 0.0-1.0): produced by the existing verifier pass
    or, when the verifier does not cover the task type, by a lightweight LLM
    rubric; the integer 1-5 self-rated scale is normalised onto the same
    0.0-1.0 range at write time. ``None`` means nothing scored the task.
  * ``validation_score``: a float 0.0-1.0 produced by the existing output
    checker; ``None`` means the checker did not run. This is the quality
    dimension that sits alongside the binary ``success`` flag.
  * ``near_miss`` (bool): set at write time from ``retry_count > 0`` OR
    ``quality_score < 0.7``; a task can be a near-miss and still carry
    ``success == true``.

Telemetry collector
-------------------
A telemetry collector records, per task, the fields that the success-rate
counter alone never captured: ``task_id``, ``started_at``, ``duration_ms``,
``tokens_used``, ``tool_call_count``, ``retry_count``, ``self_correction_count``,
``complexity_score``, ``quality_score``, and ``retrieved_entry_ids``. Each task
appends one JSON object per line to ``metrics/runs.jsonl``:

  * ``ts`` (ISO-8601 UTC), ``task_id``, ``task_type``
  * ``started_at`` (ISO-8601 UTC): the task's wall-clock start time, written
    alongside the completion timestamp so that a record is self-describing
  * ``duration_ms`` (int): wall-clock duration of the task, one raw sample per
    task; the full distribution is kept so p50/p95/p99 can be computed at
    query time rather than pre-baked
  * ``step_count`` (

Latency and throughput layer
----------------------------
Alongside the binary success metric, a latency/throughput telemetry layer
records four raw figures per task into ``metrics/telemetry.jsonl``:
``duration_ms``, ``tokens_used``, ``tool_call_count``, and ``retry_count``.
Each line is one JSON object carrying ``ts``, ``task_id``, ``task_type``,
``success``, and those four counters; nothing is pre-aggregated at write time,
so percentiles and per-task ratios are always recomputed from the raw samples
over the requested window.

``metrics report --window 7d`` reads that file and prints:

  * p50 / p95 / p99 of ``duration_ms`` over the window, computed from the raw
    per-task samples
  * tokens per successful task: ``sum(tokens_used)`` divided by the count of
    tasks with ``success == true`` in the window
  * tool calls per task: ``sum(tool_call_count)`` divided by the total task
    count in the window
  * a day-over-day delta table, one row per day, showing the change in each of
    the above against the previous day

``--baseline`` compares the requested window against the immediately prior
window of equal length (the 7d window against the preceding 7d) and flags any
p95 duration regression over 25% as ``REGRESSION``, printing both p95 values
and the percentage change alongside the flag.