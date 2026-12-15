near_miss.py — Soft-failure ("near-miss") detection for task telemetry.

Motivation
----------
A binary success/failure metric hides degradation: a run that succeeds on the
fourth retry, takes 6x the normal latency, burns 3x the tokens, or returns an
empty-but-successful payload all count as "success".  Over time the reported
success rate stays pinned at 100% while the system quietly rots.  With 0
observed failures the failure channel is *blind*: nothing is emitted, so
degradation is invisible by construction.  100% success rate and 0 failures is
a blind spot, not a clean bill of health — it hides retries, timeouts,
truncated outputs, and slow tails.

This module adds a near-miss detector that scores every task on the five
degradation signals below, emits a ``NearMiss`` event for each one to
``data/telemetry/near_misses.jsonl``, aggregates them hourly into
``data/telemetry/hourly_rollup.json``, surfaces a weekly count, and emits an
alert whenever any metric crosses 2x its trailing 7-day median — even when
there are zero hard failures.  Thresholds are controlled by a
``--sensitivity`` flag (``low`` / ``med`` / ``high``) and the calibrated
thresholds are persisted to ``config/telemetry.yaml``.

Collected per-task fields
-------------------------
``task_type``          the task signature the run belongs to.
``duration_ms``        wall-clock latency of the run.
``token_count``        tokens consumed by the run (output tokens tracked
                       separately as ``output_token_count``).
``tool_call_count``    number of tool calls issued.
``retry_count``        retries performed before the run settled.
``output_length``      length of the returned payload, compared against the
                       expected length for the ``task_signature``
                       (``output_length_ratio`` = observed / expected).
``warning_log_lines``  count of warning-level log lines emitted by the run.
``self_critique``      0-5 quality score from a cheap LLM judge, computed on a
                       10% sample of runs (``NEAR_MISS_CRITIQUE_SAMPLE_RATE``);
                       unsampled runs carry ``null``.

Signals
-------
1. ``retry_count > 0``                     the run retried at all, even though
                                           it succeeded.
2. ``duration_ms > p95(task_type)``        latency above the trailing p95 for
                                           that task_type.
3. ``output_token_count`` within 5% of the model max (truncation risk), i.e.
                                           ``output_token_count >=
                                           0.95 * model_max_output_tokens``.
4. ``tool_call_count > 3x median``         tool-call count above 3x the
                                           trailing median for the same
                                           ``task_type``.
5. ``warning_log_lines > 0``               any warning-level log line emitted
                                           by the run.

A run is a near miss when at least one signal fires (``NEAR_MISS_MIN_SIGNALS``
is configurable).  Each near miss carries a ``severity`` score in ``[0, 1]``
derived from the weighted magnitude of every signal that fired, so that a
3x-latency run with a retry is ranked above a bare retry.  Near misses are
persisted as ``NearMiss`` records in ``data/telemetry/near_misses.jsonl`` and
are surfaced by ``kb stats --near-misses`` and by the weekly count.

Sensitivity flag
----------------
``--sensitivity`` selects the threshold set used by the detector:

    low   — only gross degradation; fewest events, highest precision.
    med   — default; balanced precision/recall.
    high  — catches subtle drift; more events, more false positives.

The flag scales the multiplier on each threshold (``retry_count > 0`` is
sensitivity-independent and always fires), and the resolved values are written
back to ``config/telemetry.yaml`` under ``near_miss.thresholds`` so that the
detector, the rollup, and the alerting path all read the same calibrated
numbers:

    near_miss:
      sensitivity: med
      min_signals: 1
      duration_p95_multiplier: 1.0
      truncation_ratio: 0.95
      tool_call_median_multiplier: 3.0
      warning_log_lines: 1
      critique_sample_rate: 0.10
      alert_median_multiplier: 2.0

Near-miss rule (hourly rollup)
------------------------------
``data/telemetry/hourly_rollup.json`` is rewritten each hour and carries, per
``task_signature``: ``runs``, ``retries_per_task``, ``tool_calls_per_task``,
``wall_clock_p95``, ``token_cost_per_task``, ``output_length_ratio``,
``warning_log_lines`` and ``self_critique_mean``.  A task is flagged
``near_miss`` in the rollup when

    retries > 0  OR  duration > NEAR_MISS_DURATION_FACTOR x kb_entry_median(signature)

with ``NEAR_MISS_DURATION_FACTOR`` defaulting to 2.0.  The KB-entry median is
the median wall-clock duration of the knowledge-base entries recorded for that
``task_signature``; when no KB entry exists for the signature the trailing
median duration is used as a fallback.

Weekly count
------------
Every Sunday the collector writes a weekly summary to
``data/telemetry/weekly_near_misses.json`` containing the total near-miss
count, the per-signal breakdown, the top five task signatures by near-miss
rate, and the ``--sensitivity`` setting in force, so the weekly count is
comparable across weeks only when the sensitivity is unchanged.

Alert rule
----------
For each of the five metrics the collector keeps a trailing 7-day median.  An
alert is emitted when any metric exceeds 2x that median, regardless of the
hard-failure count, so silent degradation is reported even on a clean day.

Threshold rule
--------------
Thresholds are calibrated per ``task_type`` from the trailing 7-day window and
then scaled by the active ``--sensitivity`` setting:

    duration_p95              p95 of duration_ms over the trailing 7 days
    tool_call_median          median tool_call_count over the trailing 7 days
    truncation_ratio          0.95 x model_max_output_tokens
    warning_log_lines         >= 1 warning-level line

A task_type with fewer than ``NEAR_MISS_MIN_SAMPLES`` observations falls back
to the global threshold for its metric.  Calibrated values are persisted to
``config/telemetry.yaml`` on every run so that a restart does not silently
revert to defaults, and the persisted file is the single source of truth for
the rollup and alerting paths.