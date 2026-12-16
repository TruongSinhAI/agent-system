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
pass/fail verdict for the task and the score is the share of scorers that pass.
Scorers are supplied as a list, so callers can add or remove scorers without
changing the record schema, and the individual verdicts are retained so the
score can be decomposed after the fact.

``soft_failure`` (bool) is set when ``quality_score < 0.6`` even though
``success == true``. It is a flag on the same record, never a rewrite of
``success``: a task can be both ``success == true`` and ``soft_failure == true``,
and consumers that only read ``success`` will not see the degraded quality.

Aggregate percentiles are exposed per ``task_type``: reading
``metrics/tasks.jsonl`` over the requested window yields p50 and p95 of
``duration_ms`` grouped by ``task_type``, computed from the raw per-task
samples rather than from any stored summary.

Telemetry collector
-------------------
A telemetry collector records, per task, the fields above and appends one JSON
object per line to ``metrics/run_log.jsonl``. Nothing is pre-aggregated at
write time, so percentiles and per-task ratios are always recomputed from the
raw samples over the requested window.

Four-dimensional metrics collector
----------------------------------
A second collector replaces the binary success/fail counter outright: instead
of incrementing a pass/fail tally per task, it writes one four-dimensional
record per task to ``metrics/timeseries.jsonl``, labelled with ``task_type``.
The four dimensions are:

  * **latency** -- the raw ``duration_ms`` sample for the task, from which
    p50 / p95 / p99 are computed at read time over the window
  * **cost** -- token or API cost for the task, in the same raw form
  * ``retry_count`` -- raw retry counter for the task
  * ``tool_call_count`` -- raw tool-call counter for the task

Each line carries ``ts``, ``task_type``, and the four dimensions above; no
dimension is pre-reduced at write time, so every aggregate is recomputed from
the raw per-task samples over the requested window.

``status --metrics`` reads ``metrics/timeseries.jsonl`` and prints a 7-day
table keyed by ``task_type``, one row per task type, with the columns
``count``, ``p95_latency``, ``avg_cost``, and ``avg_retries``: ``count`` is
the number of records for that task type in the window, ``p95_latency`` is the
p95 of the raw latency samples, and ``avg_cost`` / ``avg_retries`` are the
means of the raw cost and retry dimensions over those same records.

Latency and throughput layer
----------------------------
Alongside the per-task record, a latency/throughput telemetry layer reads
``duration_ms``, ``tokens_in``/``tokens_out``, ``tool_calls``, and ``retries``
from ``metrics/run_log.jsonl``. Each line is one JSON object carrying ``ts``,
``task_id``, ``task_type``, ``status``, and those counters; nothing is
pre-aggregated at write time, so percentiles and per-task ratios are always
recomputed from the raw samples over the requested window.

``metrics report --window 7d`` reads that file and prints:

  * p50 / p95 / p99 of ``duration_ms`` over the window, computed from the raw
    per-task samples
  * tokens per completed task: ``sum(tokens_in + tokens_out)`` divided by the
    count of tasks with ``status == completed`` in the window
  * tool calls per task: ``sum(tool_calls)`` divided by the total task count in
    the window
  * a day-over-day delta table, one row per day, showing the change in each of
    the above against the previous day

``--baseline`` compares the requested window against the immediately prior
window of equal length (the 7d window against the preceding 7d) and flags any
p95 duration regression over 25% as ``REGRESSION``, printing both p95 values
and the percentage change alongside the flag.

Dashboard health panel
----------------------
``src/dashboard/health_panel.py`` renders four tiles from
``metrics/run_log.jsonl``:

  * **Throughput** -- tasks/day over the window, computed as the count of
    records divided by the number of days in the window
  * **Latency p95 trend** -- p95 of ``duration_ms`` per day, drawn as a trend
    line so that a drifting tail is visible before it breaches
  * **Cost per task** -- ``sum(cost)`` divided by the total task count in the
    window, from the raw per-task figures
  * **Retry rate** -- ``sum(retries)`` divided by the total task count in the
    window

The module also evaluates the alert rule: when p95 latency or retry rate rises
more than 25% over the trailing 7-day mean, the tile is marked ``ALERT`` and
the rule emits the offending metric, the trailing 7-day mean, and the
percentage change.