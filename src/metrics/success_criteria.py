"""Multi-dimensional outcome scoring for task execution.

The legacy success signal was binary ("did the task return without an
exception?"), which produced a misleading 100% success rate across 291 tasks
while the knowledge base stayed empty.  A single boolean cannot distinguish
"a task that ran" from "a task that solved the problem" from "a task that
solved the problem inside budget", so this module replaces it with a
four-value outcome enum recorded per task:

    SUCCESS          -- the objective was verifiably achieved on the first
                        attempt, inside budget
    PARTIAL          -- the task ran to completion but only part of the stated
                        objective was verifiably achieved
    RETRIED_SUCCESS  -- the objective was achieved, but only after at least
                        one retry (``retry_count > 0``)
    FAILED           -- the task raised, timed out, or never achieved the
                        objective

Every record also carries the measured fields ``latency_ms``, ``retry_count``,
``tokens_used`` and ``verification_score`` (a float in 0-1 produced by the
explicit acceptance-check function or the registered output validators).

The three legacy tiers are retained as derived roll-ups over the enum:

    executed   -- outcome is SUCCESS, PARTIAL or RETRIED_SUCCESS
    resolved   -- outcome is SUCCESS or RETRIED_SUCCESS
    efficient  -- the task finished inside its budget for tokens, wall-clock
                  time and tool calls

and are rolled up into the metrics

    success_rate_executed, success_rate_resolved, efficiency_score

A task that is executed but not resolved is a *silent failure*: it looks like
success to a boolean signal and like nothing at all to the knowledge base.
``OutcomeScorer.audit()`` therefore raises :class:`SilentFailureError` (or
emits an alert through the configured hook) when
``success_rate_executed == 1.0`` while ``success_rate_resolved < 0.85``.

A 100.0% success rate with zero failures is *not* accepted as evidence on its
own: until ``verification_score`` is populated for the batch, the aggregate is
reported as an unverified signal rather than as success.  Individually, any
task whose ``verification_score`` is ``None`` is reported as ``UNVERIFIED``
and is never counted as ``SUCCESS``, regardless of how it terminated.

Records are persisted to an ``outcomes`` table:

    outcomes(task_id, task_type, ts, outcome, latency_ms, retry_count,
             tokens_used, cost, tool_calls, retries, executed, resolved,
             efficient, verification_score, downstream_used, rubric_score)

plus auxiliary tables for per-task-type budgets and for the
downstream-consumption graph, which is needed to answer "did anything ever
read this output?".

Self-evaluation
---------------
On top of the externally measured outcome, every completed task is scored by
the task itself along three axes, and the weighted composite is written back
into the task record as ``self_eval_score``:

    correctness  -- verification_score blended with rubric_score, discounted
                    by the outcome (FAILED -> 0, PARTIAL -> capped at 0.5,
                    RETRIED_SUCCESS -> x0.9)
    steps        -- ``minimum_expected / steps_used``, capped at 1.0, so a
                    task that used more steps than the minimum it declared
                    pays for the extra work
    wall_time    -- ``budget_s / wall_time_s``, capped at 1.0

The composite is ``sum(weight * axis_score)`` over
:class:`SelfEvalWeights` (default 0.60 / 0.25 / 0.15), clipped to 0-1.  A
score is only written when the task terminated; a task that never completed
carries ``self_eval_score = None`` and is excluded from averages.

Reporting
---------
``metrics report --window 7d --format md`` renders a per-task-type table of
``task_type``, ``count``, ``avg_score`` and a regression flag.  A row is
flagged when its average score drops by more than 15% (relative) against the
immediately preceding window of the same length; the previous average and the
relative delta are included so the flag is auditable rather than opaque.
"""

from __future__ import annotations

import argparse
import json
import