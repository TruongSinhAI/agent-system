Task telemetry: per-task metrics, emitted as JSON lines and rolled up daily.

Replaces the old binary success/failure counter with structured collection.
Every completed task appends exactly one JSON line to
``data/metrics.jsonl`` (override with ``$TASK_METRICS_PATH``) and is
persisted to the per-day shard ``metrics/daily/<date>.jsonl``, where
``<date>`` is the UTC date of ``finished_at`` (override with
``$TASK_METRICS_DAILY_PATH``)::

    {
      "schema_version": 4,
      "task_id": "task-0187",
      "task_type": "refactor",
      "started_at": "2024-05-17T09:12:43.228090Z",
      "finished_at": "2024-05-17T09:12:44.512310Z",
      "latency_ms": 1284,
      "duration_ms": 1284,
      "prompt_tokens": 3120,
      "completion_tokens": 842,
      "tokens_in": 3120,
      "tokens_out": 842,
      "estimated_cost_usd": 0.0418,
      "cost_usd": 0.0418,
      "outcome": "unverified_success",
      "outcome_detail": "degraded_retry",
      "status": "success",
      "retry_count": 1,
      "tool_calls": 6,
      "tool_call_count": 6,
      "tool_calls_count": 6,
      "cache_hit": false,
      "degraded": false,
      "task_signature": "9f2c1a7b4e",
      "verification_method": "schema_check",
      "verification_signal": {
        "kind": "assertion",
        "result": "pass",
        "judge": null,
        "score": 0.87
      },
      "verification_score": 0.87,
      "verifier_score": 0.87,
      "schema_valid": true,
      "error_class": null
    }

The record is deliberately wider than the old boolean.  Alongside the
outcome label it now carries ``duration_ms``, ``prompt_tokens``,
``completion_tokens``, ``tool_call_count``, ``retry_count``, ``cache_hit``
and the ``degraded`` flag, so that "did it work", "how long did it take",
"what did it cost" and "how much machinery did it burn" are all answerable
from one row.  ``prompt_tokens`` and ``completion_tokens`` are the canonical
names; ``tokens_in`` / ``tokens_out`` are retained as aliases for existing
readers, and ``tool_call_count`` aliases ``tool_calls`` /
``tool_calls_count``.  ``cost_usd`` aliases ``estimated_cost_usd``.
``degraded`` is true when the task completed but only via a fallback path —
a retry, a partial verification, or a judge override — and is set at the
same point as ``outcome_detail``.  All seven new fields are copied from
values already computed during the task; none is re-derived at write time.

Timing is captured as two timestamps, ``started_at`` and ``finished_at``
(both UTC, ISO-8601), with ``latency_ms`` derived as

    latency_ms = (finished_at - started_at).total_seconds() * 1000

``duration_ms`` is kept as an alias of ``latency_ms`` for readers that have
not migrated.  The two timestamps are the source of truth: percentiles are
computed over ``latency_ms``, never over a pre-rounded duration.

Measured dimensions
-------------------

The schema is no longer a success/failure counter.  It carries four
independent dimensions, each aggregated per ``task_type``:

1. **Latency.**  ``latency_ms`` per task, rolled up to p50, p95 and p99 per
   ``task_type`` per window.  Percentiles use the nearest-rank method over
   the sorted sample; a window with fewer than 20 tasks of a given type
   reports p95/p99 as ``null`` rather than a misleading low-rank estimate.
2. **Token cost.**  ``estimated_cost_usd`` per task, with
   ``prompt_tokens`` / ``completion_tokens`` retained for cost reconciliation.
   Rolled up as mean cost per task and mean cost per task type.
3. **Tool calls.**  ``tool_call_count`` per task, rolled up as mean and p95
   per task type.
4. **Retries.**  ``retry_count`` per task, rolled up as mean retries per task
   and the share of tasks with ``retry_count > 0``.

All four are read out of the same JSON line; no dimension requires a second
pass over the record or a join to another store.

Daily shards
------------

Each completed task is appended to ``metrics/daily/<YYYY-MM-DD>.jsonl``,
where ``<date>`` is the UTC date of ``finished_at``.  Shards are append-only
and newline-delimited; a shard is created on first write of the day and is
never rewritten in place, so a crash mid-day loses at most the in-flight
record.  ``data/metrics.jsonl`` remains the unsharded stream for readers that
have not migrated to date-partitioned access; both files carry identical
lines.  Retention is 90 days of shards, after which a day is compacted into
the per-type aggregates and the shard is removed.

Hourly rollups
--------------

On every append the collector also folds the record into the hourly rollup
store ``data/rollups/hourly.parquet`` (override with
``$TASK_METRICS_ROLLUPS``), keyed by ``(hour, task_type)`` where ``hour`` is
the UTC hour truncated from ``finished_at``.  The file is a Parquet dataset
with one row group per hour and columns::

    hour              timestamp[UTC]
    task_type         string
    count             uint32
    success_count     uint32
    p50_latency_ms    float
    p95_latency_ms    float
    p99_latency_ms    float
    mean_duration_ms  float
    mean_tokens_in    float
    mean_tokens_out   float
    sum_cost_usd      float
    mean_tool_calls   float
    p95_tool_calls    float
    mean_retry_count  float
    retry_share       float
    degraded_share    float

Rollups are recomputed for the touched hour from that hour's shard lines
rather than incrementally, so a rewrite is idempotent and a crash mid-hour
leaves the previous hour's rollup intact.  Percentiles in the rollup use the
same nearest-rank method as the daily path and are ``null`` below 20
samples.  The rollup is a derived cache: it is rebuilt from the daily shards
by ``telemetry rebuild-rollups``, and never becomes the