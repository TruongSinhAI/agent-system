Task telemetry: per-task metrics, emitted as JSON lines and rolled up daily.

Replaces the old binary success/failure counter with a graded outcome record.
Every completed task appends exactly one JSON line to the per-day shard
``data/telemetry/daily_<date>.jsonl`` (override with ``$TASK_TELEMETRY_DAILY_PATH``),
where ``<date>`` is the UTC date of ``finished_at``::

    {
      "schema_version": 9,
      "task_id": "task-0187",
      "task_type": "refactor",
      "started_at": "2024-05-17T09:12:43.228090Z",
      "finished_at": "2024-05-17T09:12:44.512310Z",
      "outcome": "success_with_retry",
      "attempts": 2,
      "duration_ms": 1284,
      "tools_called": 6,
      "tokens_used": 3962,
      "recovered_from": "SchemaValidationError: missing field 'steps_expected'"
    }

``outcome`` is the graded label and takes exactly one of ``success``,
``success_with_retry``, ``partial``, ``degraded`` or ``failed``; it is written at
the same point as ``attempts`` and is never inferred from it after the fact.
``attempts`` counts every execution of the task, including the first, so a clean
run is ``1`` and a task that recovered from a failed attempt is ``2`` or more.
``duration_ms`` is the wall-clock span between ``started_at`` and ``finished_at``
read from the same clock, ``tools_called`` is the number of tool invocations the
task issued, and ``tokens_used`` is the total prompt plus completion tokens
consumed across all attempts.  ``recovered_from`` is the error string of the last
attempt that failed and was retried, or ``null`` when the task succeeded on its
first attempt; it is the only field that carries a free-form value, and it is
populated from the exception text rather than from a class name so that the shard
stays readable without a traceback store.

The record is deliberately narrower than the boolean it replaces in one respect
and wider in another: it drops the boolean entirely, because ``outcome`` answers
"did it work" and "did it work cleanly" in a single field, and it adds the three
effort counters — ``attempts``, ``tools_called``, ``tokens_used`` — so that "how
much machinery did it burn" is answerable from one row.

The headline metrics are unchanged in count but not in kind.  The 100% success
rate is retained as-is, since ``outcome`` in {``success``, ``success_with_retry``,
``degraded``} still counts as a completed task, and two metrics are added beside
it: ``first_try_rate``, the share of tasks whose ``outcome`` is ``success`` — that
is, ``attempts`` == 1 and ``recovered_from`` is null — and the p50 and p95 of
``duration_ms`` over the shard.  All three are computed from the same daily file,
so the success rate and the first-try rate can never be read off different
denominators.

These fields land in the daily shard alongside the existing columns, so a window
can be queried without touching the per-task history.  They are surfaced by
``src/cli/report_commands.py: quality_report --window 7d``, which prints the
success rate, ``first_try_rate``, p50 and p95 ``duration_ms``, mean ``attempts``
and the top-5 slowest ``task_signature`` values over the requested window.

A metrics collector now sits beside the telemetry writer and records the
per-task, non-binary signals to ``data/metrics/daily.jsonl`` (override with
``$TASK_METRICS_PATH``), one line per completed task, keyed by the UTC timestamp
of ``finished_at``::

    {
      "ts": "2024-05-17T09:12:44.512310Z",
      "task_id": "task-0187",
      "task_type": "refactor",
      "task_fingerprint": "refactor:src/cli/report_commands.py:render_row",
      "latency_ms": 1284,
      "tokens_in": 3410,
      "tokens_out": 552,
      "cost_usd": 0.01874,
      "tool_call_count": 6,
      "retry_count": 1,