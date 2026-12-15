Structured per-task telemetry for the `system` CLI.

The collector replaces the legacy binary success/failure counter with a
record-per-task telemetry stream that keeps the *shape* of a run, not just its
verdict:

    {
      "task_id":          str,
      "task_type":        str,
      "started_at":       str,   # ISO-8601, UTC
      "duration_ms":      int,
      "tokens_in":        int,
      "tokens_out":       int,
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
      "silent_failure":   bool,  # "success" with empty/invalid output
      "silent_failure_reason": str
    }

Every completed task emits one `TaskTelemetryRecord` carrying
`task_id`, `task_type`, `started_at`, `duration_ms`, `token_cost`,
`tool_calls`, `retry_count`, `success_reason` and `failure_stage`.

Records are persisted two ways:

* ``data/metrics/tasks.parquet`` -- one flat row per task, written through
  ``pandas``/``pyarrow`` when available (a ``tasks.jsonl`` sidecar is always
  kept so nothing is lost when the parquet engine is missing).
* ``data/metrics/daily/YYYY-MM-DD.jsonl`` -- daily JSONL snapshots (UTC
  calendar day, one JSON object per line) for offline trend analysis.
* ``data/metrics/daily/YYYY-MM-DD.json`` -- daily rollup for the same UTC
  calendar day: p50/p95 (and p99) latency, cost per task, retry rate, plus the
  ``success_reason`` / ``failure_stage`` histograms, merged in place on every
  flush.
* ``data/metrics/daily_summary.json`` -- per-day rollups (p50/p9