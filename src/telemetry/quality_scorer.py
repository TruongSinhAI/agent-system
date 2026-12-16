quality/scoring.py

Composite quality scoring for agent tasks.

The raw success flag is binary: a task that needed four retries, thirty
tool calls and a user correction still reads `status=success`, so the
failure counter stays at 0 while the run was anything but clean. This
module replaces that flag with a 0-100 composite quality score derived
from six per-task signals, appends every score to
`metrics/quality_log.jsonl`, feeds the `QualityTrend` dashboard widget and
evaluates the near-miss alert rule after every task.

Signals
-------
a. latency     -- run latency against the p95 baseline for the task type;
                  at or under the baseline scores 1.0 and decays to 0 at
                  2.5x the baseline.
b. retry       -- retry_count; 0 retries scores 1.0 and decays to 0 at
                  RETRY_BUDGET retries.
c. tool_calls  -- tool_call_count against the per-type tool budget; inside
                  the budget scores 1.0 and decays to 0 at 2x the budget.
d. token_cost  -- token_cost against the per-type token budget; inside the
                  budget scores 1.0 and decays to 0 at 2x the budget.
e. verification-- verification_passed; a failed verification costs its whole
                  weight outright.
f. correction  -- user_correction_detected; a detected correction costs its
                  whole weight outright.

Aggregation
-----------
`quality = 100 * (0.30 * latency + 0.20 * retry + 0.10 * tool_calls
                  + 0.10 * token_cost + 0.20 * verification + 0.10 * correction)`

Latency and retry carry the largest weight because they are the two signals
the alert rule watches; verification is next because a failed check is a
real defect, and tool calls, token cost and corrections only size the waste.

Soft-failure layer
------------------
A second, lighter scoring layer runs alongside the success/failure counter
so that a run which "succeeded" but looks wrong is still counted. Every
task emits a 0-100 score built from five weighted signals:

a. retries_used   -- retry_count against RETRY_BUDGET, same decay as above.
b. latency        -- run latency against the p95 baseline for the task type.
c. token_cost     -- token_cost against the per-task-type median token cost
                     (TOKEN_MEDIAN), not the budget; 1.0 at or under the
                     median, decaying to 0 at 2x the median.
d. output_length  -- output length anomaly against the per-type median
                     output length; a run far longer or far shorter than
                     its peers loses score symmetrically.
e. consistency    -- self-consistency check on a 10% random sample of tasks
                     (CONSISTENCY_SAMPLE_RATE); a sampled task is re-run
                     and the agreement with the original output is scored,
                     unsampled tasks score 1.0 and pay no weight.

Scores are appended to `telemetry/scores.jsonl` as one JSON object per task
carrying the raw signals, the per-signal scores, the composite score, the
task type and the `soft_failure` flag. Any task scoring below
SOFT_FAILURE_THRESHOLD (60) is flagged `soft_failure=True` even when
`status=success`, and `score_distribution` is exposed in the daily summary
as the bucketed histogram plus the mean, p50, p95 and soft-failure rate.

Post-task scorer
----------------
`score_post_task` runs after the success flag has been set and reduces the
same run to a 1-5 grade from four weighted signals: verifier/assertion pass
rate on the output, retry or self-correction count, latency against the p50
for the task type, and token cost against the per-type budget. The grade is
advisory only and never rewrites `status`.

Post-task quality scorer
------------------------
`score_task_quality` is the per-task scorer that complements the binary
success flag. It runs once per completed task, before the record is
flushed, and returns a single 0-1 quality value built from four signals:

a. tool_efficiency -- tool calls made against the minimal number of calls
                     the task needed (`minimal_tool_calls`, taken from the
                     task plan or, when absent, from the per-type floor).
                     1.0 when calls <= minimal, decaying to 0 at 3x minimal.
b. retries         -- retry/self-correction count; 0 scores 1.0, decaying
                     to 0 at RETRY_BUDGET.
c. conformance     -- output length and format checked against the task's
                     expected schema (`expected_schema`): schema match,
                     required fields present, and length inside the
                     per-type expected band. Full conformance scores 1.0;
                     a schema mismatch scores 0 outright, and a length
                     outside the band decays symmetrically to 0 at 2x the
                     band edge.
d. wall_clock      -- wall-clock latency against the per-task-type p50
                     baseline; at or under the p50 scores 1.0, decaying to
                     0 at 3x the p50.

Aggregation:
`task_quality = 0.30 * tool_efficiency + 0.25 * retries
                + 0.30 * conformance + 0.15 * wall_clock`

Conformance and tool efficiency dominate because they are the two signals
that separate a clean run from a run that merely reported success; retries
are next; wall clock is the lightest weight because a slow-but-correct run
is still a correct run.

Every scored task is appended to `telemetry/quality.jsonl` as one JSON
object per task carrying `task_id`, `task_type`, `status`, the raw signals
(`tool_calls`, `minimal_tool_calls`, `retries`, `output_length`,
`wall_clock_ms`, `schema_ok`), the per-signal scores, the composite
`task_quality` in 0-1, and a `trace` reference to the run's trace file.

Per-task completion scorer
--------------------------
`score_completed_task` is the completion-time scorer. It is invoked by the
task runner the moment a task reaches a terminal state, and it reduces the
run to a single 0-1 score from four boolean signals, each weighted:

`score = 0.4 * (retries_used == 0)
       + 0.3 * (latency_ms < p50_for_task_type)
       + 0.2 * (tokens_used < token_budget_for_task_type)
       + 0.1 * (no_manual_correction)`

The weights say what the scorer is for: a clean, retry-free run is worth
40% of the score on its own, staying inside the p50 latency for the task
type is worth 30%, staying inside the per-type token budget is worth 20%,
and never having to be corrected by a human is worth the remaining 10%.
Every term is boolean, so a score is always one of 0.0, 0.1, 0.2, 0.3, 0.4,
0.5, 0.6, 0.7, 0.8, 0.9 or 1.0, and a perfect run is 1.0.

`p50_for_task_type` and `token_budget_for_task_type` are read from the same
per-type baseline table the other scorers use, so the thresholds move with
the task type rather than being global constants.

The scorer appends one JSON object per completed task to
`metrics/quality.jsonl` carrying `task_id`, `task_type`, `status`,
`retries_used`, `latency_ms`, `tokens_used`, `token_budget`,
`manual_correction`, the four boolean terms, the composite `score`, and a
`ts` timestamp. The file is append-only and is the sole input to the
`kb score` command.

The hook is registered as a non-blocking post-hook on the task runner: it
is dispatched after the task record has been flushed and the success flag
has been set, it is never awaited by the runner's completion path, and any
exception raised inside the scorer is swallowed and logged so that a broken
scorer can never fail, retry or delay the task that produced it.

CLI
---
