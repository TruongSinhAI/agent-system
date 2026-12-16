Task telemetry: per-task metrics, emitted as JSON lines and rolled up daily.

Replaces the old binary success/failure counter with a graded outcome record.
Every completed task appends exactly one JSON line to the per-day shard
``data/telemetry/daily_<date>.jsonl`` (override with ``$TASK_TELEMETRY_DAILY_PATH``),
where ``<date>`` is the UTC date of ``finished_at``::

    {
      "schema_version": 13,
      "task_id": "task-0187",
      "task_type": "refactor",
      "task_domain": "schema-migration",
      "started_at": "2024-05-17T09:12:43.228090Z",
      "finished_at": "2024-05-17T09:12:44.512310Z",
      "outcome": "success_degraded",
      "retry_count": 1,
      "duration_ms": 1284,
      "tool_calls_count": 6,
      "token_in": 3120,
      "token_out": 842,
      "tokens_used": 3962,
      "cost_usd": 0.0141,
      "confidence": 0.82,
      "quality_score": 0.79,
      "p50_ms_at_write": 640,
      "recovered_from": "SchemaValidationError: missing field 'steps_expected'"
    }

``outcome`` is the graded label and takes exactly one of ``success``,
``success_degraded``, ``partial`` or ``failure``; it is written at the same point as
``retry_count`` and is never inferred from it after the fact.  ``duration_ms``,
``token_in``, ``token_out``, ``tool_calls_count`` and ``retry_count`` are required on
every row — a row missing any of the five is rejected at write time rather than
defaulted.  ``tokens_used`` is the sum of ``token_in`` and ``token_out`` and is
written for convenience only; readers that need the split use the two component
fields.  ``tool_calls_count`` replaces the former ``tool_call_count`` field and is
the number of tool invocations the task issued, one per

## Confidence score

``confidence`` is a float in ``[0, 1]`` derived from signature match strength: the
task's signature (``task_type`` plus its normalized intent string) is looked up in
the knowledge index and the confidence is the match strength of the best hit,
scaled to the unit interval.  An exact signature match scores ``1.0``; a fuzzy or
partial match scores proportionally to its similarity; a task whose lookup returns
no entry scores ``0.0`` and is counted as novel by the roll-up.  The value is
written at completion time and is never recomputed from later index changes, so a
row's confidence reflects the index state at the moment the task finished.

## QualitySnapshot collector

The daily roll-up is produced by a ``QualitySnapshot`` collector, which reads the
per-day JSONL shard and emits one aggregated snapshot per day.  It is the only
writer of the metrics file; nothing else touches ``data/metrics/``.

Beyond the total/success/failure counts carried over from the previous roll-up, the
snapshot records:

- **p50/p95 latency per task domain** — ``duration_ms`` percentiles grouped by
  ``task_domain`` (the coarser grouping of ``task_type``), exposed as the rolling
  per-domain aggregates.  Domains with fewer than 20 tasks in the day report
  ``p95_ms: null`` rather than a percentile over a short tail.
- **p50/p95 latency per task type** — the same percentiles grouped by ``task_type``.
  Types with fewer than 20 tasks in the day report ``p95_ms: null`` rather than a
  percentile over a short tail.
- **token and cost per task** — ``token_in``, ``token_out``, ``tokens_used`` and
  ``cost_usd`` divided by task count, reported per task type and per domain and once
  as an overall mean.
- **retry count distribution** — a histogram keyed by ``retry_count``
  (``"0"``, ``"1"``, ``"2"``, ``"3+"``), so the share of clean runs is readable
  directly.
- **confidence distribution** — the mean and p10 of ``confidence`` per task domain,
  so a domain whose signature matches have drifted shows up as a falling mean.
- **tool-error rate by tool name** — failed invocations over total invocations,
  keyed by tool name; tools with zero invocations are omitted.
- **novelty ratio** — the fraction of tasks whose signature has no matching
  knowledge entry, i.e. those written with ``confidence`` of ``0.0``.  A signature
  is a task's ``task_type`` plus its normalized intent string; a task counts as
  novel when the lookup returns no entry.

The snapshot is persisted to ``data/metrics/daily-YYYY-MM-DD.json``
(override with ``$TASK_METRICS_DAILY_PATH``), one file per UTC day, written
atomically via a temp file and rename so a partial write is never visible.

## Metrics API queries

Two queries are added to the metrics API over the rolling window of daily
snapshots and per-day shards::

    task metrics slow_tasks [--domain D] [--threshold-ms N] [--limit N]
    task metrics high_retry_tasks [--domain D] [--min-retries N] [--limit N]

``slow_tasks`` returns tasks whose ``duration_ms`` exceeds the p95 for their domain
over the trailing window, or an explicit ``--threshold-ms`` when given, ordered
slowest first.  ``high_retry_tasks`` returns tasks whose ``retry_count`` is at least
``--min-retries`` (default ``1``), ordered by retry count then by recency.  Both
accept ``--domain`` to restrict to one task domain and ``--limit`` to cap the
result; both read only, and neither writes to ``data/metrics/``.

## Regression guard

After each daily snapshot is written, the collector compares the p95 duration of
every task domain against the same domain's p95 in