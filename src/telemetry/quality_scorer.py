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
for the task type, and token