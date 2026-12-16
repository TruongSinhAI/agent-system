Multi-dimensional task scoring and daily quality reporting.

This module replaces the previous binary (pass/fail) notion of task success with
a multi-axis telemetry layer. Success rate is saturated at 100% and therefore
carries no signal, so every task execution records the following axes:

    * ``latency_ms``                 - wall clock duration of the task
    * ``tokens_in`` / ``tokens_out`` - input and output tokens consumed
    * ``cost_usd``                   - billed cost for the task
    * ``retry_count``                - number of retries performed
    * ``tool_call_count``            - total tool invocations (fatal or not)
    * ``self_critique_score``        - 0-10 score from a lightweight judge rubric
                                      (completeness, relevance, formatting)
    * ``user_correction``            - True when the same ``task_id`` is re-run
                                      within ``USER_CORRECTION_WINDOW_SECONDS``

Call :func:`record` at the end of every task to append one JSON line to
``data/metrics/daily.jsonl``, and serve :func:`health_quality_payload` from
``GET /health/quality`` to expose 7-day p50/p95 latency, cost per task and
retry rate per task type.

On top of that rubric layer this module carries a *quality telemetry* layer
(:class:`TaskSignal`, :class:`QualityTelemetry`, :class:`DailyRollup`) that
records the non-binary per-task signals ``duration_ms``, ``token_in`` /
``token_out``, ``tool_call_count``, ``retry_count`` and a ``self_score`` in
``[0, 1]`` produced by a cheap heuristic (:class:`SelfScoreHeuristic`: output
length versus expected length, schema validity and an empty-output check).
Signals are rolled up per day into ``metrics/daily.jsonl`` together with p50 /
p95 latency, mean ``self_score`` and ``success_rate``.

:func:`health_widget` (``--widget health``) renders a 7-day sparkline of
``success_rate`` alongside p95 latency and mean ``self_score``, and flags any
day where ``success_rate`` is 100% but p95 latency or mean ``self_score``
degrades by more than 20% against the trailing 7-day mean.

Near-miss telemetry
-------------------

``success`` is a binary flag that hides almost everything interesting: a task
that succeeded on its fourth retry, after three tool errors, in twice the usual
latency and with half the expected output is indistinguishable from a clean
run. :class:`NearMissTelemetry` therefore records, per task:

    * ``retry_count``            - retries performed before the terminal attempt
    * ``tool_error_count``       - tool invocations that returned an error
    * ``duration_ms``            - wall clock duration of the task
    * ``p95_baseline_ms``        - the p95 latency baseline in force at the time
    * ``output_validation_score``- 0-1 score from :class:`OutputValidator`
                                   (cheap schema / heuristic checker)
    * ``degraded``               - True when ``success`` is True but any axis is
                                   poor

A task is *degraded* when it succeeded yet retries >=
``NEAR_MISS_RETRY_THRESHOLD``, or tool errors >=
``NEAR_MISS_TOOL_ERROR_THRESHOLD``, or ``duration_ms`` exceeds
``NEAR_MISS_LATENCY_FACTOR`` times the p95 baseline, or
``output_validation_score`` < ``NEAR_MISS_VALIDATION_THRESHOLD``.

``metrics report --window 7d`` prints the success rate, the degraded rate,
p50/p95 latency and the top-5 degraded task types over the requested window.

Near-miss quality scoring
-------------------------

A 100.0% success rate with zero failures is an uninformative signal, so every
task is additionally scored on four *soft-failure* axes by
:class:`NearMissSignal` and collapsed into a single composite
``quality_score`` in ``[0, 1]`` that is logged alongside the binary outcome:

    * ``latency_ratio``          - ``duration_ms`` divided by the p95 baseline
                                   for the task's *category*
                                   (:data:`NEAR_MISS_CATEGORY_BASELINES`),
                                   flagged when it exceeds 1.0
    * ``retry_count > 0``        - any retry at all is a soft failure
    * ``verification_score``     - 0-1 score from :class:`VerificationScorer`;
                                   flagged when it is < 0.8
    * ``human_correction``       - True when the user re-runs or edits the same
                                   ``task_id`` within
                                   ``HUMAN_CORRECTION_WINDOW_SECONDS`` (600s)

``quality_score`` is the weighted mean of the four axis scores with the
weights in :data:`NEAR_MISS_AXIS_WEIGHTS`; a task that succeeded on every axis
scores 1.0 and a task that tripped all four scores 0.0. :class:`NearMissLog`
persists these records to ``data/metrics/near_miss.jsonl`` and
:func:`near_misses_command` implements ``telemetry near-misses --window 7d``,
which ranks tasks by ``quality_score`` even though they "succeeded".

Near-miss scorer (``score_run``)
--------------------------------

The scorer above is axis-driven; :func:`score_run` is the single entry point
callers use at the end of a task. It takes the task description and the produced
output and returns a single float in ``[0, 1]`` built from four *weighted*
signals:

    * ``retry_count``                        weight 0.3
    * ``tool_error_count

Graded outcome telemetry
------------------------

The binary success flag is replaced outright by a *graded* outcome. Every task
records the following per-task axes via :class:`GradedOutcome`:

    * ``duration_ms``      - wall clock duration of the task
    * ``retry_count``      - retries performed before the terminal attempt
    * ``token_cost``       - billed token cost for the task (in and out)
    * ``tool_call_count``  - total tool invocations, fatal or not
    * ``self_rating``      - one of ``clean``, ``recovered``, ``slow``,
                             ``ambiguous``, assigned by :class:`SelfRating`

``self_rating`` is derived, not free-form: a run with no retries, no tool
errors and a ``duration_ms`` at or below the p95 baseline for its signature is
``clean``; a run that needed at least one retry or tool error but still
produced output is ``recovered``; a run whose ``duration_ms`` exceeds
``SLOW_LATENCY_FACTOR`` times the p95 baseline is ``slow``; and a run whose
output fails the cheap schema check, is empty, or was re-run within
``AMBIGUOUS_WINDOW_SECONDS`` is ``ambiguous``. Ratings are ordered by
severity, so the worst applicable rating wins.

Each graded record is appended to ``data/metrics/graded.jsonl`` and rolled up
per day into ``metrics/daily.jsonl`` by :class:`GradedRollup`, which emits
``p50_latency_ms``, ``p95_latency_ms``, ``retry_rate``, ``token_cost``,
``tool_call_count`` and the per-rating counts for that day.

:func:`quality_trend_widget` (``--widget quality_trend``) renders the
14-day dashboard: p50 and p95 latency, the retry rate and the share of tasks
rated ``recovered`` or ``ambiguous``, all bucketed per day. The widget flags
any *signature* (the task type plus its configured category) whose p95 latency
rises by more than 40% week-over-week, comparing the trailing 7-day p95
against the preceding 7-day p95, and prints the offending signature with both
percentiles and the percentage delta.