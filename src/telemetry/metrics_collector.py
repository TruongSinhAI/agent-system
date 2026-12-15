Structured per-task telemetry for the `system` CLI.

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

Every completed task emits one `TaskTelemetryRecord` carrying
`task_id`, `task_type`, `started_at`, `ended_at`, `duration_ms`,
`prompt_tokens`, `completion_tokens`, `token_cost`, `cost_usd`,
`tool_calls`, `tool_call_count`, `retry_count`, `exit_code`,
`verification_passed`, `success_reason` and `failure_stage`.

Latency, token consumption, tool usage and cost are captured per task rather
than folded into a single success/failure counter:

* `started_at` / `ended_at` are stamped around the task body (both UTC,
  ISO-8601) and `duration_ms` is derived from them, so a missing end stamp
  never silently produces a zero-latency sample.
* `duration_ms` is pushed into a rolling histogram that supports p50/p95/p99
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
* `exit_code` and `verification_passed` are captured independently. A clean
  exit (`exit_code == 0`) is *not* treated as proof of success: the
  post-condition check writes `verification_passed`, and the two are compared
  to produce the divergence rate.

Records are persisted four ways:

* ``data/metrics/tasks.parquet`` -- one flat row per task, written through
  ``pandas``/``pyarrow`` when available (a ``tasks.jsonl`` sidecar is always
  kept so nothing is lost when the parquet engine is missing).
* ``data/metrics/daily/YYYY-MM-DD.jsonl`` -- daily JSONL snapshots (UTC
  calendar day, one JSON object per line) for offline trend analysis.
* ``data/metrics/daily/YYYY-MM-DD.json`` -- daily rollup for the same UTC
  calendar day: p50/p95 (and p99) latency, cost per task, retry rate, tool-call
  count, plus the ``success_reason`` / ``failure_stage`` histograms, merged in
  place on every flush.
* ``data/metrics/daily_summary.json`` -- per-day rollups (p50/p95/p99 latency,
  task count, average and total cost) used to render the digest trend line.
* ``metrics/history.db`` -- SQLite database holding the per-task rows and the
  daily rollups, so latency and cost trends survive restarts and can be
  queried without replaying the JSONL files. The schema is created
  idempotently on first use; every flush appends within a single transaction.

Querying the window

`system metrics report --window 7d` prints a table of task_type x
{count, p50_ms, p95_ms, p99_ms, avg_tokens, avg_cost_usd, total_cost_usd},
computed from `metrics/history.db` over the trailing window:

    $ system metrics report --window 7d
    task_type          count   p50_ms   p95_ms   p99_ms   avg_tokens  avg_cost_usd  total_cost_usd
    codegen               412     8420    21930    38110       19340         0.0412          16.97
    refactor               96     6115    18402    30988       11205         0.0271           2.60
    review                233     1290     3480     5920        4310         0.0088           2.05
    ALL                   741     6980    20140    36220       15020         0.0301          21.62

`--window` accepts `Nd`/`Nh` durations (`7d`, `24h