near_miss.py — Soft-failure ("near-miss") detection for task telemetry.

Motivation
----------
A binary success/failure metric hides degradation: a run that succeeds on the
fourth retry, takes 6x the normal latency, burns 3x the tokens, or returns an
empty-but-successful payload all count as "success".  Over time the reported
success rate stays pinned at 100% while the system quietly rots.  With 0
observed failures the failure channel is *blind*: nothing is emitted, so
degradation is invisible by construction.

This module adds four *independent* near-miss signals, emits one verdict per
run to ``metrics/near_misses.jsonl``, rolls them up daily to
``telemetry/rollups/YYYY-MM-DD.json``, and exposes the aggregates needed by the
"Silent Degradation" dashboard widget.

Signals
-------
1. ``retries_per_task``   retry_count > 0 even though the run finally succeeded.
2. ``tool_calls_per_task`` tool-call count above the trailing p95 for the
                          same ``task_signature``.
3. ``wall_clock_p95``     wall-clock latency > 3x the p95 of the trailing 7-day
                          window for the same ``task_signature``.
4. ``token_cost_per_task`` token/cost spend > 2x the trailing 7-day median.
5. ``validation``         output validation warnings present, or the result was
                          empty while still marked successful (post-hoc
                          validation required).

A run is a near miss when at least one signal fires (``NEAR_MISS_MIN_SIGNALS``
is configurable).  Each near miss carries a ``severity`` score in ``[0, 1]``
derived from the weighted magnitude of every signal that fired, so that a
3x-latency run with a retry is ranked above a bare retry.  Near misses are
persisted as ``near_miss`` records and are surfaced by
``kb stats --near-misses``.

Near-miss rule (rollup)
-----------------------
A task is flagged ``near_miss`` in the daily rollup when

    retries > 0  OR  duration > NEAR_MISS_DURATION_FACTOR x kb_entry_median(signature)

with ``NEAR_MISS_DURATION_FACTOR`` defaulting to 2.0.  The KB-entry median is
the median wall-clock duration of the knowledge-base entries recorded for that
``task_signature``; when no KB entry exists for the signature the trailing
median duration is used as a fallback.  The rollup for a day is written to
``telemetry/rollups/YYYY-MM-DD.json`` and carries the four per-task aggregates:
``retries_per_task``, ``tool_calls_per_task``, ``wall_clock_p95`` and
``token_cost_per_task``.

Threshold rule
