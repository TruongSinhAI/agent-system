Task telemetry: per-task metrics, emitted as JSON lines and rolled up daily.

Replaces the old binary success/failure counter with a graded outcome record.
Every completed task appends exactly one JSON line to the per-day shard
``data/telemetry/daily_<date>.jsonl`` (override with ``$TASK_TELEMETRY_DAILY_PATH``),
where ``<date>`` is the UTC date of ``finished_at``::

    {
      "schema_version": 11,
      "task_id": "task-0187",
      "task_type": "refactor",
      "started_at": "2024-05-17T09:12:43.228090Z",
      "finished_at": "2024-05-17T09:12:44.512310Z",
      "outcome": "success_with_retry",
      "retry_count": 1,
      "duration_ms": 1284,
      "tool_calls": ["read_file", "read_file", "edit_file", "run_tests", "run_tests", "git_diff"],
      "tokens_in": 3104,
      "tokens_out": 858,
      "cost_usd": 0.0141,
      "degraded": true,
      "recovered_from": "SchemaValidationError: missing field 'steps_expected'"
    }

``outcome`` is the graded label and takes exactly one of ``success``,
``success_with_retry``, ``partial``, ``degraded`` or ``failed``; it is written at
the same point as ``retry_count`` and is never inferred from it after the fact.
``retry_count`` counts only the retries, not the first execution, so a clean run is
``0`` and a task that recovered from a failed attempt is ``1`` or more; the total
number of executions is ``retry_count + 1``.  ``duration_ms`` is the wall-clock span
between ``started_at`` and ``finished_at`` read from the same clock.  ``tool_calls``
is the ordered list of tool invocations the task issued, one entry per call, so the
call count is ``len(tool_calls)`` and the sequence is recoverable from the row;
``tokens_in`` and ``tokens_out`` are the prompt and completion tokens consumed across
all attempts, and ``cost_usd`` is the priced sum of those two counts at the rates in
force for the attempt.  ``task_type`` is the coarse label already carried by the task
record and is the grouping key for every aggregate below.  ``recovered_from`` is the
error string of the last attempt that failed and was retried, or ``null`` when the
task succeeded on its first attempt; it is the only field that carries a free-form
value, and it is populated from the exception text rather than from a class name so
that the shard stays readable without a traceback store.

``degraded`` is a boolean flag, not an outcome: it is ``true`` when the task
completed but either issued at least one retry (``retry_count`` >= 1) or ran longer
than the p95 of ``duration_ms`` for its ``task_type``.  The latency half of the test
is evaluated at write time against the trailing 7-day p95 for that task type, falling
back to the global trailing p95 when a type has fewer than 20 rows in the window; the
threshold in force is recorded on the row as ``p95_ms_at_write`` so a later change of
window does not silently reinterpret old rows.  ``degraded`` and ``outcome`` are
independent: a task may be ``degraded`` with ``outcome`` ``success``, and a task with
``outcome`` ``failed`` is never flagged degraded.

The record is deliberately narrower than the boolean it replaces in one respect
and wider in another: it drops the boolean entirely, because ``outcome`` answers
"did it work" and "did it work cleanly" in a single field, and it adds the effort
counters — ``retry_count``, ``tool_calls``, ``tokens_in``, ``tokens_out``,
``duration_ms``, ``degraded`` — so that "how much machinery did it burn" and "did it
burn it cleanly" are answerable from one row.

The headline metrics are unchanged in count but not in kind.  The 100% success
rate is retained as-is, since ``outcome`` in {``success``, ``success_with_retry``,
``degraded``} still counts as a completed task, and three metrics are added beside
it: ``first_try_rate``, the share of tasks whose ``outcome`` is ``success`` — that
is, ``retry_count`` == 0 and ``recovered_from`` is null — the p50 and p95 of
``duration_ms`` over the shard, and the ``degraded_rate``, the share of completed
tasks with ``degraded`` true.  All four are computed from the same daily file, so the
success rate, the first-try rate and the degraded rate can never be read off
different denominators.

These fields land in the daily shard alongside the existing columns, so a window
can be queried without touching the per-task history.  They are surfaced by
``src/cli/report_commands.py: metrics report --window 7d`` (``stats`` is kept as a
deprecated alias), which accepts ``--by task_type`` and prints a table with one row
per ``task_type`` giving the task count, the p50 and p95 of ``duration_ms``, the mean
``cost_usd`` per task, the retry rate — the share of tasks with ``retry_count`` > 0 —
and the degraded rate over the requested window; omitting ``--by`` prints the
ungrouped totals.  Each invocation appends the same rows to ``metrics/history.jsonl``
(override with ``$TASK_METRICS_HISTORY_PATH``) so the trend charts can be drawn from
a single append-only file.  ``--window`` accepts the same durations as the rest of the
CLI (``7d``, ``24h``, ``30d``) and ``--by`` currently accepts only ``task_type``.

A metrics collector now sits beside the telemetry writer and records the
per-task, non-binary signals to a daily JSONL rollup at
``metrics/daily/<date>.json`` (override with ``$TASK_METRICS_DAILY_PATH``), one
line per completed task, keyed by the UTC timestamp of ``finished_at``::

    {
      "ts": "2024-05-17T09:12:44.512310Z",
      "task_type": "refactor",
      "duration_ms": 1284,
      "tool_calls": 6,
      "tokens_in": 3104,
      "tokens_out": 858,
      "cost_usd": 0.0141,
      "retry_count": 1,
      "degraded": true,
      "outcome": "success_with_retry"
    }

On top of that daily rollup a metrics layer aggregates the same per-task signals —
``duration_ms``, ``tokens_in``, ``tokens_out``, ``tool_call_count``, ``retry_count``
and ``cost_usd`` — into hourly buckets written to
``metrics/rollups/{YYYY-MM-DD-HH}.json`` (override with ``$TASK_METRICS_ROLLUP_PATH``),
one file per UTC hour of ``finished_at``::

    {
      "hour": "2024-