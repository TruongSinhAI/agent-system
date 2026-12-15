```python
#!/usr/bin/env python3
"""Structured telemetry for agent runs.

This module replaces the previous single aggregate success-rate counter with a
structured telemetry store:

* ``MetricsStore.record(event)``      -> append-only newline-delimited JSON in
                                        ``data/telemetry/events.jsonl``
* ``MetricsStore.rollup(daily=True)`` -> derived rollup in
                                        ``data/telemetry/daily.json``
* ``MetricsStore.slice_by(dim)``      -> in-memory grouping by any dimension
* ``metrics report --window 7d --by task_class`` -> CLI table with count,
  p50/p95 latency, median quality, retry rate and cost per task class.

Event schema (all records carry the same keys)::

    {
      "ts":            ISO-8601 UTC timestamp,
      "task_id":       str,
      "task_class":    str,
      "agent_type":    str,
      "model":         str,
      "duration_ms":   float,
      "tokens_in":     int,
      "tokens_out":    int,
      "steps":         int,
      "retries":       int,
      "tool_calls":    int,
      "outcome":       "success" | "failure" | "partial" | ...,
      "quality_score": float,
      "error_class":   str | null
    }

Per-task telemetry (added)::

* ``TaskTelemetryRecorder.record(...)`` -> append-only NDJSON in
  ``data/telemetry/tasks.ndjson`` with fields
  ``{ts, task_id, type, status, duration_ms, tokens_in, tokens_out,
     cost_usd, retries, tools[]}``
* ``metrics report [--window 7d]``      -> task count by type, p50/p95/p99
  duration, tokens and cost per task type, retry rate and tool-call fan-out.
* ``metrics dashboard``                 -> 7-day sparkline for volume, cost
  and latency.

Per-task metrics store (added)::

* ``TaskMetricsStore.record(...)``      -> append-only NDJSON in
  ``metrics/tasks.jsonl`` with fields
  ``{timestamp, task_signature, duration_ms, tokens_in, tokens_out,
     cost_usd, tool_calls, kb_hit, quality_score}``
* ``TaskMetricsStore.query(signature, window)`` / ``metrics.query(...)``
                                        -> count, p50/p95 duration, mean cost
  and mean quality for one task signature.
* ``TaskMetricsStore.anomalies(...)`` / ``metrics.anomalies(...)``
                                        -> flags any signature whose p95
  duration or mean cost exceeds ``2x`` its trailing 30-day baseline.

