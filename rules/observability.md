No silent success
Every task must emit a structured record containing task_type, duration_ms, token_cost, and tool_calls. A task that completes without emitting a record is treated as a failure.

Confidence gating
Knowledge entries below confidence 3 are candidates for retrieval but are never auto-promoted into prompts.

Weekly digest
Every Monday, emit a digest containing task volume, per-type p95 latency, cost total, top 5 most-reused knowledge entries, and any canary regressions from the prior week.