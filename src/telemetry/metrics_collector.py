Structured per-task telemetry for the `agent` CLI.

The collector replaces the legacy binary success/failure counter with a
record-per-task telemetry stream that keeps the *shape* of a run, not just its
verdict:

    {
      "task_id":          str,
      "task_type":        str,
      "started_at":       str,   # ISO-8601, UTC
      "ended_at":         str,   # ISO-8601, UTC
      "duration_ms":      int,
      "prompt_tokens":    int,
      "completion_tokens": int,
      "tokens_in":        int,   # alias of prompt_tokens
      "tokens_out":       int,   # alias of completion_tokens
      "token_cost":       float,
      "cost_usd":         float,
      "tool_calls":       [str, ...],
      "tool_call_count":  int,
      "retry_count":      int,
      "validation_score": float, # 0.0 - 10.0
      "verifier_name":    str,
      "error_class":      str,
      "exit_code":        int,     # raw process exit status (0 == clean exit)
      "verification_passed": bool, # independent post-condition, NOT exit_code == 0
      "success_reason":   str,
      "failure_stage":    str,
      "self_reported_success": bool,  # the task said "done"
      "verified_success":      bool,  # an independent post-condition agreed
      "verifier_name":    str,
      "output_bytes":     int,
      "artifact_count":   int,
      "silent_failure":   bool,  # "success" with empty/invalid output
      "silent_failure_reason": str
    }

The collector is registered on the existing task-completion callback, so call
sites need no extra instrumentation: every completed task emits one
`TaskTelemetryRecord` carrying
`task_id`, `task_type`, `started_at`, `ended_at`, `duration_ms`,
`prompt_tokens`, `completion_tokens`, `token_cost`, `cost_usd`,
`tool_calls`, `tool_call_count`, `retry_count`, `exit_code`,
`verification_passed`, `success_reason` and `failure_stage`. The same callback
also drives the daily rollup job, so aggregation is never a separate step that
can be forgotten at a call site.

Latency, token consumption, tool usage, cost and a heuristic quality score are
captured per task rather than folded into a single success/failure counter:

* `started_at` / `ended_at` are stamped around the task body (both UTC,
  ISO-8601) and `duration_ms` is derived from them, so a missing end stamp
  never silently produces a zero-latency sample.
* `duration_ms` is pushed into a rolling histogram that supports p50/p90/p95/p99
  queries. The histogram is bucketed and decays over time, so percentiles
  reflect recent behaviour instead of being dominated by the first runs ever
  recorded.
* `prompt_tokens`, `completion_tokens` and the computed `cost_usd` are read
  off the provider response and attached to the same task trace record, so a
  single row answers "how long did it take", "what did it cost" and "did it
  work". Cost is also broken down per `task_type` so an expensive task class
  cannot hide inside an aggregate average.
* `tool_calls` and `tool_call_count` are recorded per task alongside the
  provider usage, which is what makes "cost per task type" attributable rather
  than guessed at after the fact.
* `retry_count` is recorded per task, not merely summed at the end of a run.
* `validation_score` is a heuristic 0.0-10.0 quality score computed from the
  verifier verdict, output size and silent-failure checks, so a task that
  passed but produced little of value is distinguishable from one that passed
  cleanly.
* `exit_code` and `verification_passed` are captured independently. A clean
  exit (`exit_code == 0`) is *not* treated as proof of success: the
  post-condition check writes `verification_passed`, and the two are compared
  to produce the divergence rate.

Success rate alone is a binary signal that saturates at 100%: once a run is
green, further degradation is invisible until it becomes a failure. Latency
percentiles (p50/p90/p99), token consumption, tool-call counts and retry counts
are the metrics that actually reveal that degradation while it is still
cheap to fix, so they are collected per task and rolled up per day.

Records are persisted five ways:

* ``data/metrics/tasks.parquet`` -- one flat row per task, written through
  ``pandas``/``pyarrow`` when available (a ``tasks.jsonl`` sidecar is always
  kept so nothing is lost when the parquet engine is missing).
* ``data/metrics/daily/YYYY-MM-DD.jsonl`` -- daily JSONL snapshots (UTC
  calendar day, one JSON object per line) for offline trend analysis, carrying
  the per-task latency, token, tool-call-count and retry-count fields above.
* ``data/telemetry/daily_<date>.jsonl`` -- daily telemetry rollup for the same
  UTC calendar day (``<date>`` is ``YYYY-MM-DD``), one JSON object per line,
  carrying the per-task latency, token, cost, retry-count, tool-call-count and
  quality-score fields above.
* ``data/metrics/daily/YYYY-MM-DD.json`` -- daily rollup for the same UTC
  calendar day: p50/p90/p95 (and p99) latency, cost per task, retry rate, tool-call
  count, plus the ``success_reason`` / ``failure_stage`` histograms, merged in
  place on every flush.
* ``data/metrics/daily_summary.json`` -- per-day rollups (p50/p90/p95/p99 latency,
  task count, average and total cost) used to render the digest trend line.
* ``metrics/history.db`` -- SQLite database holding the per-task rows and the
  daily rollups written by the rollup job, so latency and cost trends survive
  restarts and can be queried without replaying the JSONL files. The schema is
  created idempotently on first use; every flush appends within a single
  transaction.

Querying the window

`agent stats --window 7d` prints a table of task_type x
{count, p50_ms, p90_ms, p95_ms, p99_ms, avg_tokens, avg_tool_calls,
avg_retries, avg_cost_usd, total_cost_usd}, computed from
`metrics/history.db` over the trailing window. `--by-kind` groups
the rows by `task_type` and appends an `ALL` row.

`agent metrics summary --days 7` prints the aggregate view over the trailing
`--days` window (default 7), reading the `data/telemetry/daily_<date>.jsonl`
rollups and falling back to `metrics/history.db` when a day's file is absent:

    days:            7
    tasks:           412
    p50_latency_ms:  1840
    p95_latency_ms:  12250
    cost_per_task:   0.0412 USD
    retry_rate:      0.183

`p50_latency_ms` / `p95_latency_ms` come from the rolling