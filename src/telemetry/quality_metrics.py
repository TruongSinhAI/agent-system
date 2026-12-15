#!/usr/bin/env python3
"""Task runner instrumentation: per-task quality/latency metrics + `report quality`.

Records, for every task execution (not just a binary success flag):
  * duration_ms
  * retry_count
  * tool_call_count
  * tokens_used
  * steps_taken
  * soft_failure (bool) -- set when a task reported success but:
      - triggered at least one retry,
      - took a fallback path,
      - produced empty or truncated output,
      - was re-invoked within 120s of a previous "successful" run.

Near-miss telemetry (added): every task also records
  * retry_count            -- retries before final outcome
  * self_corrections       -- tool calls rejected by the harness, or re-issued
                              with different arguments (a "do-over" signal)
  * latency_p50 / latency_p95 -- per-task attempt latency percentiles (ms)
  * token_cost             -- tokens consumed (prompt + completion)
  * human_intervention_flag-- set when a human had to step in (approve, redo,
                              supply missing input, or override the outcome)

A daily "silent failure" digest lists tasks that reported success yet carried
>=1 retry or >=1 self-correction -- i.e. tasks that were not *clean* successes.

Non-binary quality tracking (added): a 100% success rate hides how *well* a task
ran, so every task also emits a quality record carrying
  * latency_p50 / latency_p95   -- per-task attempt latency percentiles (ms)
  * token_cost                  -- tokens consumed, aggregated per task_type
  * retry_count / repair_count  -- retries plus downstream repair passes
  * first_pass_correctness      -- score from any downstream validation
                                   (1.0 = correct on the first pass, 0.0 = not)
Those records are appended to `data/telemetry/quality.jsonl`, and a 7-day
rolling baseline is computed per task_type. Any task whose latency or cost
exceeds 2x its baseline is flagged `degraded` even when it succeeds.

Non-binary quality metrics (added): the telemetry pipeline now carries a
per-task quality record that goes beyond the binary success flag:
  * latency_p50 / latency_p95   -- per-task attempt latency percentiles (ms)
  * token_cost                  -- tokens consumed (prompt + completion)
  * retry_count                 -- attempts before the task settled
  * tool_call_count             -- tool calls issued by the task
  * near_miss (bool)            -- task succeeded but required >=1 retry,
                                   >=2x the task_type median latency, or
                                   exceeded its cost budget
These records are appended to `metrics/quality_daily.jsonl` (append-only, one
JSON object per line) and are surfaced by the `dashboard:quality` widget, which
renders a 7-day sparkline of the near-miss rate and of p95 latency alongside the
existing success-rate gauge.

Quality dashboard signals (added): because the headline success rate is
saturated at 100%, four non-binary signals are tracked per task and surfaced
through the `status --quality` widget:
  1. retry_count                   -- attempts before the task settled
  2. output_validation_warnings    -- schema / parse / length check failures
  3. latency_p50 / latency_p95     -- per task_type latency percentiles (ms)
  4. tokens_and_estimated_cost     -- per task_type token burn + USD estimate
They are appended to `data/metrics/quality.jsonl` (append-only, one JSON object
per line) and rendered as a 7-day sparkline table plus a "regression watch"
section that flags any task_type whose p95 latency or warning rate rose >25%
week-over-week.

Quality scoring layer (added): the binary success flag is supplemented by a
weighted 0..1 score computed per task from five non-binary dimensions:
  * latency      -- duration_ms vs the task_type p95 baseline
  * cost         -- tokens_used vs the per-task token budget
  * retries      -- retry_count (each retry costs a fixed fraction)
  * tool_calls   -- tool_call_count vs the expected tool-call budget
  * output_length-- deviation of the output length from the task_type median
The composite score is appended to `metrics/quality_daily.jsonl` (append-only,
one JSON object per line) and surfaced by `report quality --window 7d`.

Silent-failure detector (added): a task counted as `success` is flagged when it
  * made 0 tool calls,
  * produced empty / whitespace-only output, or
  * produced output matching a known boilerplate template.
Silent failures are recorded on the daily quality record and reported
separately from the composite score.

Quality-metrics layer (added): a further layer that goes beyond binary
success/failure records, per task execution:
  * latency_ms          -- wall-clock duration of the task
  * token_cost          -- tokens consumed (prompt + completion), in USD where
                           a per-model price table is available
  * retry_count         -- attempts before the task settled
  * human_edit_distance -- normalized diff between the first draft and the final
                           accepted output (0.0 = accepted verbatim, 1.0 = fully
                           rewritten by a human)
  * self_critique       -- 1-5 score from a cheap evaluator model (5 = no
                           defects found, 1 = materially defective output)
These records are appended to `metrics/daily.jsonl` (append-only, one JSON
object per line) and are exposed by `metrics report --window 7d` plus three
dashboard widgets:
  1. latency p50 / p95 trend            -- per task_type, over the window
  2. cost-per-task trend by task_type   -- token_cost averaged per task_type
  3. "silent regression" alert          -- fires when retry_count or
                                           human_edit_distance rises even while
                                           the success rate stays at 100%

Metrics are appended to `data/metrics.jsonl` (one JSON object per line,
append-only; later amendments for the same run_id are folded in at read time).

CLI:
    python task_runner_metrics.py report quality [--days 7] [--json]
    python task_runner_metrics.py report quality --window 7d [--json]
    python task_runner_metrics.py metrics report --window 7d [--json]
    python task_runner_metrics.py digest --last 7d [--json]
    python task_runner_metrics.py widget success-vs-clean-success [--json]
    python task_runner_metrics.py widget latency-trend [--window 7d] [--json]
    python task_runner_metrics.py widget cost-per-task [--window 7d] [--json]
    python task_runner_metrics.py widget silent-regression [--window 7d] [--json]
    python task_runner_metrics.py widget dashboard:quality [--window 7d] [--json]
    python task_runner_metrics.py quality baseline [--days 7] [--json]
    python task_runner_metrics.py status --quality [--days 7] [--json]
    python task_runner_metrics.py demo            # synthetic run for smoke testing

Alerts (logged at WARN):
    * p95 duration up >25% week-over-week
    * soft-failure rate >5
    * near-miss rate >20% over the 7-day window
    * silent regression: retry_count or human_edit_distance rising while the
      success rate remains at 100%
"""