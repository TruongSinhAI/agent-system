Multi-dimensional task outcome scoring for the agent harness.

Adds four sub-scores per task alongside the existing binary ``success`` flag:

    completeness      did every stated sub-requirement get an addressed output block?
    verification      was the result checked by an independent mechanism?
    efficiency        tokens / latency / tool-calls vs. rolling median for task_class
    revision_count    how many times the task was re-run or edited afterwards

Sub-scores are persisted to the metrics table and surfaced through:

    metrics report --window 7d
    Dashboard > Outcome Quality  (4 sparklines over 14d + cost/successful-task trend)

The binary ``success`` flag is additionally superseded by a five-axis quality
scorer (:func:`score_task`) which returns a normalized :class:`QualityScore`:

    outcome_validity        did the output pass a schema / assertion check?
    efficiency              tokens and wall-clock vs. the playbook baseline from the KB
    retries                 self-corrections before success (normalized, 1.0 == none)
    first_pass_resolution   did it succeed without human escalation?
    cost_ratio              actual cost / expected cost

    composite = 0.4*outcome + 0.2*efficiency + 0.2*first_pass
              + 0.1*(1 - retries) + 0.1*cost_ratio

Every score is appended to ``metrics/quality_history.parquet`` and the daily
report surfaces ``mean_quality_7d`` and ``quality_p10``.

Per-task quality score (separate from the binary success flag)
--------------------------------------------------------------

:func:`task_quality_score` returns a float in ``[0.0, 1.0]``:

    score = 0.4*first_attempt_success
          + 0.2*latency_percentile
          + 0.2*token_efficiency
          + 0.2*output_verification

It is exposed on the dashboard as the ``TaskQualityTrend`` widget, which plots
the rolling 24h mean of the score alongside the existing success-rate line, and
is filtered by the report generator's ``--quality-threshold`` flag (default
``0.7``), which lists tasks that passed ``success`` but scored below the
threshold.

Near-miss detector
------------------

:func:`near_miss_score` grades every task 0-100 on five axes, independent of
the binary ``success`` flag:

    output_validation   did the output pass its schema / assertion check?
    retries             self-corrections before the task settled
    latency             wall-clock vs. the task-type p95 (full marks at/below p95)
    tool_calls          tool-call count vs. the task-type median
    output_integrity    non-empty and not truncated

    score = 100 * (0.35*output_validation + 0.15*retries + 0.20*latency
                   + 0.15*tool_calls + 0.15*output_integrity)

Any task scoring below :data:`NEAR_MISS_THRESHOLD` (70) is flagged
``degraded`` even when it is marked successful, and is appended to the
``near_misses`` log (``metrics/near_misses.jsonl`` plus the ``near_misses``
SQLite table). Near misses are surfaced with:

    metrics near-misses --last 7d

Task quality dimension (0-100)
------------------------------

Binary ``success`` cannot express *how* a task was performed, so
:func:`score_task` grades every trace 0-100 on four weighted axes:

    latency_vs_p50         wall-clock vs. the task-class p50 (25 pts)
    token_cost_vs_p50      token spend vs. the task-class p50 (25 pts)
    retry_count            self-corrections before settling (20 pts)
    human_correction_flag  a human had to correct the output (30 pts)

    score = latency_vs_p50 + token_cost_vs_p50 + retry_count
            + human_correction_flag

The human-correction axis is wired through the task CLI: passing
``--was-correct`` to a task run records a correction even when the task
reports ``success``, so a corrected-but-green task still loses the full 30
points. Scores are appended to ``metrics/quality_daily.jsonl`` and surfaced
with:

    metrics quality --window 7d --top-worst 20

Composite quality score (per task, aggregated by task_type)
-----------------------------------------------------------

:func:`composite_quality_score` produces a single normalized number in
``[0.0, 1.0]`` that goes beyond the binary ``success`` flag:

    output_validity           did the output pass its schema / assertion check? (0.40)
    latency_percentile_score  wall-clock vs. the task-type distribution (0.25)
    retry_count_inverted      1 / (1 + retries) -- no self-corrections scores 1.0 (0.20)
    token_efficiency          expected tokens / actual tokens, capped at 1.0 (0.15)

    quality = 0.4*output_validity + 0.25*latency_percentile_score
            + 0.2*retry_count_inverted + 0.15*token_efficiency

The score is emitted per task by :func:`emit_task_quality`, which appends one
record per task to ``metrics/quality_scores.jsonl`` and folds it into the
per-``task_type`` aggregates written to ``data/metrics/quality_daily.json``
as ``p50`` / ``p95`` / ``mean`` / ``n``. The aggregates are exposed by the CLI:

    metrics quality --by task_type --last 7d

and by the dashboard widget ``WorstTaskTypes`` (:func:`worst_task_types_widget`),
which renders the five lowest-scoring task types by p50 over the selected
window.

Composite per-task quality score (replaces the binary success flag)
-------------------------------------------------------------------

:func:`trace_quality_score` grades every trace 0-100 on four weighted axes and
is the single quality signal the harness reports; the binary ``success`` flag
is retained only as a compatibility column:

    output_validated   did the output pass its schema / parse check?      (0.40)
    efficiency         duration vs. the task-type p50 (1.0 at or below)   (0.25)
    tool_economy       1 - tool_calls / expected_calls, floored at 0.0     (0.20)
    no_retries         1.0 when retries == 0, else 1 / (1 + retries)      (0.15)

    quality_score = 100 * (0.40*output_validated + 0.25*efficiency
                          + 0.20*tool_economy

Weighted composite quality score (complements the binary success flag)
----------------------------------------------------------------------

:func:`weighted_quality_score` computes a single normalized number in
``[0.0, 1.0]`` from four axes, so that a task which "succeeded" slowly,
expensively, or only after a human fix still scores below a clean one:

    normalized_latency        latency / p50(task_type), inverted so faster == higher
    normalized_token_cost     tokens / p50(task_type), inverted so cheaper == higher
    retry_rate                retries / max(1, retries + 1), inverted
    human_correction_flag     1.0 when a human corrected the output, else 0.0

    quality = w1*(1/normalized_latency)
            + w2*(1/normalized_token_cost)
            + w3*(1 - retry_rate)
            + w4*(1 - human_correction_flag)

with default weights :data:`QUALITY_WEIGHTS` = ``[0.3, 0.3, 0.2, 0.2]``
(latency, token cost, retries, human correction). Weights are overridable per
call and via ``--quality-weights w1,w2,w3,w4``; they are normalized to sum to
1.0 before use, and each inverted axis is clamped to ``[0.0, 1.0]`` so a
pathologically fast task cannot inflate the composite.

The score is persisted per task in the same log as the success/failure record
(``metrics/task_outcomes.jsonl``), as an additional ``quality`` field on the
existing line -- no separate log is written, so success/failure and quality
stay in lockstep for every task. Records missing any of the four inputs
(e.g. no ``p50`` for an unseen task type, or no ``human_correction`` field)
are scored on the available axes with the missing weight redistributed
proportionally, and are tagged ``quality_partial: true``.

Surfacing:

    stats --quality                 per-task