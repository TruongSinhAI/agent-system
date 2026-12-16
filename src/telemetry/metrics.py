Task telemetry: per-task metrics, emitted as JSON lines and rolled up daily.

Replaces the old binary success/failure counter with a graded outcome record.
Every completed task appends exactly one JSON line to the per-day shard
``data/telemetry/daily_<date>.jsonl`` (override with ``$TASK_TELEMETRY_DAILY_PATH``),
where ``<date>`` is the UTC date of ``finished_at``::

    {
      "schema_version": 12,
      "task_id": "task-0187",
      "task_type": "refactor",
      "started_at": "2024-05-17T09:12:43.228090Z",
      "finished_at": "2024-05-17T09:12:44.512310Z",
      "outcome": "success_degraded",
      "retry_count": 1,
      "duration_ms": 1284,
      "tool_call_count": 6,
      "tokens_used": 3962,
      "cost_usd": 0.0141,
      "quality_score": 0.79,
      "p50_ms_at_write": 640,
      "recovered_from": "SchemaValidationError: missing field 'steps_expected'"
    }

``outcome`` is the graded label and takes exactly one of ``success``,
``success_degraded``, ``partial`` or ``failure``; it is written at the same point as
``retry_count`` and is never inferred from it after the fact.  ``duration_ms``,
``tokens_used``, ``retry_count`` and ``tool_call_count`` are required on every row —
a row missing any of the four is rejected at write time rather than defaulted.
``retry_count`` counts only the retries, not the first execution, so a clean run is
``0`` and a task that recovered from a failed attempt is ``1`` or more; the total
number of executions is ``retry_count + 1``.  ``duration_ms`` is the wall-clock span
between ``started_at`` and ``finished_at`` read from the same clock.
``tool_call_count`` is the number of tool invocations the task issued, one per

## QualitySnapshot collector

The daily roll-up is produced by a ``QualitySnapshot`` collector, which reads the
per-day JSONL shard and emits one aggregated snapshot per day.  It is the only
writer of the metrics file; nothing else touches ``data/metrics/``.

Beyond the total/success/failure counts carried over from the previous roll-up, the
snapshot records:

- **p50/p95 latency per task type** — ``duration_ms`` percentiles grouped by
  ``task_type``.  Types with fewer than 20 tasks in the day report ``p95_ms: null``
  rather than a percentile over a short tail.
- **token and cost per task** — ``tokens_used`` and ``cost_usd`` divided by task
  count, reported per task type and once as an overall mean.
- **retry count distribution** — a histogram keyed by ``retry_count``
  (``"0"``, ``"1"``, ``"2"``, ``"3+"``), so the share of clean runs is readable
  directly.
- **tool-error rate by tool name** — failed invocations over total invocations,
  keyed by tool name; tools with zero invocations are omitted.
- **novelty ratio** — the fraction of tasks whose signature has no matching
  knowledge entry.  A signature is a task's ``task_type`` plus its normalized
  intent string; a task counts as novel when the lookup returns no entry.

The snapshot is persisted to ``data/metrics/daily-YYYY-MM-DD.json``
(override with ``$TASK_METRICS_DAILY_PATH``), one file per UTC day, written
atomically via a temp file and rename so a partial write is never visible.

## ``report daily`` CLI command

``QualitySnapshot`` is exposed through a new subcommand::

    task report daily [--date YYYY-MM-DD] [--days N] [--json] [--no-trend]

``--date`` selects the day to report on (default: today, UTC).  ``--days`` sets the
trend window (default 7).  ``--json`` prints the snapshot instead of the rendered
table.  ``--no-trend`` suppresses the trend table.

The report renders a 7-day trend table with one row per day and columns for total,
success, failure, p50/p95 latency, tokens per task, cost per task, retry-0 share,
and novelty ratio.

Any metric that degrades by more than 20% week-over-week is flagged inline in the
report output with a ``DEGRADED`` marker and repeated in a summary block at the
foot of the report.  Week-over-week compares the mean of the trailing 7 days
against the mean of the 7 days before it; a day with no snapshot counts as a gap
and is not interpolated, and a metric is not flagged when either window has fewer
than three days of data.

## Timeseries metrics collector

Alongside the daily roll-up, a ``TimeseriesCollector`` appends one row per task to
``metrics/timeseries.jsonl`` (override with ``$TASK_METRICS_TIMESERIES_PATH``), so
latency and cost can be charted at task granularity rather than only per day::

    {
      "ts": "2024-05-17T09:12:44.512310Z",
      "task_id": "task-0187",
      "task_type": "refactor",
      "latency_ms": 1284,
      "token_in": 3120,
      "token_cost_usd": 0.0141,
      "tool_call_count": 6,
      "retry_count": 1
    }

``latency_ms`` is the same wall-clock span as ``duration_ms`` in the telemetry row,
read from the same clock, and is written under the timeseries-only name so the two
files can be joined on ``task_id`` without ambiguity.  ``token_in`` is the input
token count for the task; ``token_cost_usd`` is the priced cost of that task and is
carried over verbatim from the telemetry row's ``cost_usd``.  ``tool_call_count``
and ``retry_count`` are copied unchanged, so a row missing any of the five fields is
rejected at write time rather than defaulted, exactly as for the telemetry shard.
Rows are appended in ``finished_at`` order and the file is never rewritten in place,
so a crash mid-append leaves at most a truncated final line, which readers discard.

## ``agent metrics --dashboard`` command

The timeseries file is rendered by a terminal dashboard::

    agent metrics --dashboard [--window N] [--by task_type] [--alert p95_latency>5000]

``--window`` sets the trend window in days (default 7).  ``--by`` groups the panels
by task type (default) or by tool name.  The dashboard draws five panels, each with
a 7-day trend sparkline beneath it:

- **p50/p95/p99 latency by task type** —