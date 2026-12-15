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
`tool_calls`, `retry_count`, `success_reason` and `failure_stage`.

Latency, token consumption and cost are captured per task rather than folded
into a single success/failure counter:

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
  work".

Records are persisted four ways:

* ``data/metrics/tasks.parquet`` -- one flat row per task, written through
  ``pandas``/``pyarrow`` when available (a ``tasks.jsonl`` sidecar is always
  kept so nothing is lost when the parquet engine is missing).
* ``data/metrics/daily/YYYY-MM-DD.jsonl`` -- daily JSONL snapshots (UTC
  calendar day, one JSON object per line) for offline trend analysis.
* ``data/metrics/daily/YYYY-MM-DD.json`` -- daily rollup for the same UTC
  calendar day: p50/p95 (and p99) latency, cost per task, retry rate, plus the
  ``success_reason`` / ``failure_stage`` histograms, merged in place on every
  flush.
* ``data/metrics/daily_summary.json`` -- per-day rollups (p50/p95/p99 latency,
  task count, average and total cost) used to render the digest trend line.
* ``metrics/history.db`` -- SQLite database holding the per-task rows and the
  daily rollups, so latency and cost trends survive restarts and can be
  queried without replaying the JSONL files. The schema is created
  idempotently on first use; every flush appends within a single transaction.

Querying the window

``system metrics --window 7d`` prints a table of task_type x
{count, p50_ms, p95_ms, p99_ms, avg_tokens, avg_cost_usd, total_cost_usd},
computed from ``metrics/history.db`` over the trailing window:

    $ system metrics --window 7d
    task_type          count   p50_ms   p95_ms   p99_ms   avg_tokens  avg_cost_usd  total_cost_usd
    codegen               412     8420    21930    38110       19340         0.0412          16.97
    refactor               96     6115    18402    30988       11205         0.0271           2.60
    review                233     1290     3480     5920        4310         0.0088           2.05
    ALL                   741     6980    20140    36220       15020         0.0301          21.62

``--window`` accepts ``Nd``/``Nh`` durations (``7d``, ``24h``, ...) and
``--json`` emits the same rows as JSON for scripting.

Silent failure detection

A 100.0% success rate with 0 failures over 7 days is statistically
suspicious: it is far more likely to mean the success criterion is
under-specified than that every task was perfect. The collector therefore
never trusts the task's own verdict and instruments three additional signals
alongside the binary success flag:

* **self_reported_success vs. verified_success.** `self_reported_success` is
  what the task claims when it returns; `verified_success` is decided
  independently by a post-condition check named in `verifier_name` (the
  artifact exists, the tests pass, the schema validates, ...). A task can be
  `self_reported_success=true` and `verified_success=false`, which is the
  canonical silent failure and is tagged `silent_failure=true` with a
  `silent_failure_reason`.
* **retry_count per task.** Retries are recorded per task (not just summed at
  the end of a run), so a run that only "succeeds" on attempt 4 is visible.
  `metrics.retry_total` is the window sum and the daily rollup also carries a
  retry rate.
* **empty_output_rate.** Tasks that report success but produced zero bytes or
  no artifacts are counted separately. `output_bytes` and `artifact_count`
  are stamped on every record, and `empty_output_rate` is the share of
  successful tasks in the window that produced nothing.

These are exposed as metrics and rolled up per day and per window:

    metrics.success_verified     float   verified_success / tasks in window
    metrics.retry_total          int     sum of retry_count over the window
    metrics.empty_output_rate    float   successful tasks with 0 bytes / successes

`system metrics` prints them next to the reported figures:

    $ system metrics --window 7d --show-success
    reported_success_rate   100.00%
    verified_success_rate    97.85%   (725/741 verified)
    divergence                2.15%   > 2% threshold
    retry_total               63      (8.5% of tasks retried)
    empty_output_rate         4.1%    (30 successful tasks produced nothing)

Alerting

If `verified_success_rate` diverges from `reported_success_rate` by more than
2%, the collector raises an alert rather than reporting a clean run:

    ALERT success_verification_drift: reported 100.00% vs verified 97.85%
        (divergence 2.15% > 2.00% over 7d, n=741)
        30 silent failures: