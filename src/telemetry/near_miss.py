near_miss.py — Soft-failure ("near-miss") detection for task telemetry.

Motivation
----------
A binary success/failure metric hides degradation: a run that succeeds on the
fourth retry, takes 6x the normal latency, burns 3x the tokens, or returns an
empty-but-successful payload all count as "success".  Over time the reported
success rate stays pinned at 100% while the system quietly rots.  With 0
observed failures the failure channel is *blind*: nothing is emitted, so
degradation is invisible by construction.

This module adds a near-miss collector that records, per task, the five
degradation signals below, persists every record to
``data/telemetry/near_misses.jsonl``, aggregates them hourly into
``data/telemetry/hourly_rollup.json``, and emits an alert whenever any metric
crosses 2x its trailing 7-day median — even when there are zero hard failures.

Collected per-task fields
-------------------------
``duration_ms``        wall-clock latency of the run.
``token_count``        tokens consumed by the run.
``tool_call_count``    number of tool calls issued.
``retry_attempts``     retries performed before the run settled.
``output_length``      length of the returned payload, compared against the
                       expected length for the ``task_signature``
                       (``output_length_ratio`` = observed / expected).
``self_critique``      0-5 quality score from a cheap LLM judge, computed on a
                       10% sample of runs (``NEAR_MISS_CRITIQUE_SAMPLE_RATE``);
                       unsampled runs carry ``null``.

Signals
-------
1. ``retries_per_task``        retry_attempts > 0 even though the run succeeded.
2. ``tool_calls_per_task``     tool-call count above the trailing p95 for the
                               same ``task_signature``.
3. ``wall_clock_p95``          duration_ms > 3x the p95 of the trailing 7-day
                               window for the same ``task_signature``.
4. ``token_cost_per_task``     token spend > 2x the trailing 7-day median.
5. ``output_length``           observed payload length deviates from the
                               expected length for the signature (including
                               empty-but-successful payloads).
6. ``self_critique``           sampled judge score below threshold.

A run is a near miss when at least one signal fires (``NEAR_MISS_MIN_SIGNALS``
is configurable).  Each near miss carries a ``severity`` score in ``[0, 1]``
derived from the weighted magnitude of every signal that fired, so that a
3x-latency run with a retry is ranked above a bare retry.  Near misses are
persisted as ``near_miss`` records and are surfaced by
``kb stats --near-misses``.

Near-miss rule (hourly rollup)
------------------------------
``data/telemetry/hourly_rollup.json`` is rewritten each hour and carries, per
``task_signature``: ``runs``, ``retries_per_task``, ``tool_calls_per_task``,
``wall_clock_p95``, ``token_cost_per_task``, ``output_length_ratio`` and
``self_critique_mean``.  A task is flagged ``near_miss`` in the rollup when

    retries > 0  OR  duration > NEAR_MISS_DURATION_FACTOR x kb_entry_median(signature)

with ``NEAR_MISS_DURATION_FACTOR`` defaulting to 2.0.  The KB-entry median is
the median wall-clock duration of the knowledge-base entries recorded for that
``task_signature``; when no KB entry exists for the signature the trailing
median duration is used as a fallback.

Alert rule
----------
For each of the five metrics the collector keeps a trailing 7-day median.  An
alert is emitted when any metric exceeds 2x that median, regardless of the
hard-failure count, so silent degradation is reported even on a clean day.

Threshold rule