#!/usr/bin/env python3
"""
Task quality metrics.

Adds a soft-failure detector to the task runner: every task is scored 0-100 on
three axes -- completeness (were the expected outputs produced?), rework (was
the task retried / re-prompted?) and human_correction (did a user edit the
result?).  The score is emitted as `quality_score` next to the existing
success/fail flag in the daily metrics log, and a new subcommand

    metrics quality --since 7d

reports the mean, the p10 tail and the 20 lowest-scoring tasks (with their
input_signature) over an arbitrary lookback window.

On top of that this module carries a quality + latency layer so that
`success` is no longer the only signal a task emits.  Per task it records

    quality_score      0..1, from output validation checks / self-critique
    latency_ms         wall-clock cost of the task
    retry_count        internal retries that never surfaced as a failure
    tool_call_count    number of tool invocations the task made

The daily report publishes p50/p95 latency and the mean quality_score
alongside success_rate, and counts `near_miss` (retry_count > 0 or
quality_score < 0.7).  near_miss is the leading indicator: it replaces
failed_tasks as the trigger for investigation.

This module also carries the near-miss detector and its reporting surface:

    near_misses table   one row per near-miss task, persisted to disk
    daily summary line  success_rate, p50/p95 duration, tokens/task,
                        retry_rate, near_miss_count, kb_hit_rate
    dashboard widget    four 7-day sparklines (success rate, p95 latency,
                        retry rate, KB hit rate)

Finally it carries the composite quality-scoring layer that runs alongside the
binary success flag.  For every task it computes latency_ms, token_cost,
retry_count, verification_score (0-1 from an automated checker covering output
schema validity, non-empty result, absence of truncation and absence of error
strings in the output) and a composite quality

    quality = 0.4*verification + 0.3*latency_percentile + 0.3*(1 - normalized_cost)

Each record is appended to metrics/quality.jsonl and

    metrics summary --window 7d

returns p50/p95 latency, mean quality and cost per task type.

The last layer is the saturation-aware metrics layer.  Once a task type runs
cleanly its success_rate pins at 100.0% and stops discriminating, so four
graded signals are computed per task instead:

    latency_p50/p95/max   per task_type, over the report window
    soft_failure          retry_count > 0 even when the task ultimately succeeds
    tokens_per_successful_task   cost-efficiency score
    first_attempt_success_rate  successes with retry_count == 0