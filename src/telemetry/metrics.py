Task telemetry: per-task metrics, emitted as JSON lines and rolled up daily.

Replaces the old binary success/failure counter with a graded outcome record.
Every completed task appends exactly one JSON line to the per-day shard
``data/telemetry/daily_<date>.jsonl`` (override with ``$TASK_TELEMETRY_DAILY_PATH``),
where ``<date>`` is the UTC date of ``finished_at``::

    {
      "schema_version": 10,
      "task_id": "task-0187",
      "task_type": "refactor",
      "started_at": "2024-05-17T09:12:43.228090Z",
      "finished_at": "2024-05-17T09:12:44.512310Z",
      "outcome": "success_with_retry",
      "retry_count": 1,
      "duration_ms": 1284,
      "tool_calls": 6,
      "tokens_in": 3104,
      "tokens_out": 858,
      "cost_usd": 0.0141,
      "recovered_from": "SchemaValidationError: missing field 'steps_expected'"
    }

``outcome`` is the graded label and takes exactly one of ``success``,
``success_with_retry``, ``partial``, ``degraded`` or ``failed``; it is written at
the same point as ``retry_count`` and is never inferred from it after the fact.
``retry_count`` counts only the retries, not the first execution, so a clean run is
``0`` and a task that recovered from a failed attempt is ``1`` or more; the total
number of executions is ``retry_count + 1``.  ``duration_ms`` is the wall-clock span
between ``started_at`` and ``finished_at`` read from the same clock, ``tool_calls``
is the number of tool invocations the task issued, ``tokens_in`` and ``tokens_out``
are the prompt and completion tokens consumed across all attempts, and ``cost_usd``
is the priced sum of those two counts at the rates in force for the attempt.
``task_type`` is the coarse label already carried by the task record and is the
grouping key for every aggregate below.  ``recovered_from`` is the error string of
the last attempt that failed and was retried, or ``null`` when the task succeeded on
its first attempt; it is the only field that carries a free-form value, and it is
populated from the exception text rather than from a class name so that the shard
stays readable without a traceback store.

The record is deliberately narrower than the boolean it replaces in one respect
and wider in another: it drops the boolean entirely, because ``outcome`` answers
"did it work" and "did it work cleanly" in a single field, and it adds the effort
counters — ``retry_count``, ``tool_calls``, ``tokens_in``, ``tokens_out``,
``duration_ms`` — so that "how much machinery did it burn" is answerable from one
row.

The headline metrics are unchanged in count but not in kind.  The 100% success
rate is retained as-is, since ``outcome`` in {``success``, ``success_with_retry``,
``degraded``} still counts as a completed task, and two metrics are added beside
it: ``first_try_rate``, the share of tasks whose ``outcome`` is ``success`` — that
is, ``retry_count`` == 0 and ``recovered_from`` is null — and the p50 and p95 of
``duration_ms`` over the shard.  All three are computed from the same daily file,
so the success rate and the first-try rate can never be read off different
denominators.

These fields land in the daily shard alongside the existing columns, so a window
can be queried without touching the per-task history.  They are surfaced by
``src/cli/report_commands.py: stats --window 7d --by task_type``, which prints a
table with one row per ``task_type`` giving the task count, the p50 and p95 of
``duration_ms``, the mean ``cost_usd`` and the retry rate — the share of tasks with
``retry_count`` > 0 — over the requested window, and which appends the same rows to
``metrics/history.jsonl`` (override with ``$TASK_METRICS_HISTORY_PATH``) so the
trend charts can be drawn from a single append-only file.  ``--window`` accepts the
same durations as the rest of the CLI (``7d``, ``24h``, ``30d``) and ``--by``
currently accepts only ``task_type``; omitting ``--by`` prints the ungrouped totals.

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
      "outcome": "success_with_retry"
    }

The collector reads the same in-memory record the telemetry writer consumes, so the
two files cannot disagree; the daily rollup is the source for ``stats``, and each
``stats`` invocation appends its per-``task_type`` rows to ``metrics/history.jsonl``
as::

    {
      "window": "7d",
      "by": "task_type",
      "window_start": "2024-05-10T00:00:00Z",
      "task_type": "refactor",
      "count": 412,
      "p50_duration_ms": 918,
      "p95_duration_ms": 4310,
      "mean_cost_usd": 0.0166,
      "retry_rate": 0.11
    }

Rows are appended, never rewritten, so a chart of retry rate or p95 latency per
task type over time is a straight read of that file.