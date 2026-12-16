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
truncated outputs, and slow tails.  The daily digest therefore never prints a
bare percentage: it prints ``Success rate: 100.0% (soft failures: N)`` so that
a clean-looking day still carries its soft-anomaly count.

This module adds a near-miss scorer that scores every task on the degradation
signals below, appends one record per near-miss run to
``near_miss_events.jsonl``, and surfaces the count in the daily summary under
the label ``soft failures``.  The scorer is exposed as
``src/telemetry/near_miss.py:scan(window='7d') -> list[NearMiss]``.  Thresholds
are controlled by a ``--sensitivity`` flag (``low`` / ``med`` / ``high``) and
the calibrated thresholds are persisted to ``config/telemetry.yaml``.

Public API
----------
    src/telemetry/near_miss.py

        def scan(window: str = '7d') -> list[NearMiss]

``scan`` reads the telemetry window (default 7 days), computes the per-
``task_signature`` rolling medians and p95s over that window, evaluates the
six near-miss conditions, and returns one ``NearMiss`` per flagged run ordered
by descending ``severity``.  Each returned record is also appended to
``near_miss_events.jsonl``.

Collected per-task fields
-------------------------
``task_type``          the task signature the run belongs to.
``step_count``         steps (agent turns / tool-call rounds) taken by the run,
                       compared against the cluster median for the
                       ``task_signature`` (``step_ratio`` = observed / median).
``latency_ms``         wall-clock latency of the run, compared against the
                       per-signature p95 latency.
``token_count``        tokens consumed by the run, compared against the
                       per-signature p95 token count.
``tool_call_count``    number of tool calls issued.
``retried_tool_calls`` tool calls that were retried (any retry counts).
``output_truncated``   true when the output was truncated by a length/limit
                       guard or rewritten by a post-processing pass.
``output_length``      length of the returned payload, compared against the
                       expected length for the ``task_signature``
                       (``output_length_ratio`` = observed / expected) and
                       against the trailing per-type median output length.
``user_correction``    true when a user correction or follow-up message landed
                       within 5 minutes of run completion.
``warning_log_lines``  count of warning-level log lines emitted by the run.
``self_critique``      0-5 quality score from a cheap LLM judge, computed on a
                       10% sample of runs (``NEAR_MISS_CRITIQUE_SAMPLE_RATE``);
                       unsampled runs carry ``null``.

Near-miss conditions
--------------------
An entry is flagged as a near miss when **any** of the following fires; the
conditions are OR-ed, so a single tripped signal is enough:

    STEP_RATIO          step_count > 1.5x the cluster median step count for
                        that ``task_signature`` (``near_miss_step_ratio``).
    LATENCY_P95         latency_ms > 2x the per-signature p95 latency
                        (``near_miss_latency_p95_mult``).
    TOKEN_P95           token_count > 2x the per-signature p95 token count.
    TOOL_RETRY          any tool call in the run was retried.
    OUTPUT_TRUNCATED    output was truncated or rewritten by a post-pass.
    USER_CORRECTION     a user correction/follow-up message arrived within 5
                        minutes of completion.

Each fired condition is recorded as an independently tagged anomaly in the
record's ``anomalies`` list.  The remaining signals below are recorded as
annotations for triage but do not, on their own, flip the near-miss decision:

    SHORT_OUTPUT          output_length < 20% of the per-task-type median
                          output length (truncated or empty-but-successful
                          payload).
    SWALLOWED_TOOL_ERROR  any tool call in the run returned an error that was
                          not propagated to the caller.
    WARNING_LINES         warning_log_lines > 0 — any warning-level log line
                          emitted by the run.

A run is a near miss when at least one of the six conditions above fires
(``NEAR_MISS_MIN_SIGNALS`` is configurable).  Each near miss carries a
``severity`` score in ``[0, 1]`` derived from the weighted magnitude of every
signal that fired, so that a 3x-median-step run with a retried tool call is
ranked above a bare retry:

    severity = clamp(0.20 * min(step_ratio / 1.5, 1.0)
                   + 0.35 * min(latency_ratio_p95 / 2.0, 1.0)
                   + 0.25 * min(token_ratio_p95 / 2.0, 1.0)
                   + 0.20 * min(retried_tool_calls, 3) / 3
                   + 0.15 * output_truncated_flag
                   + 0.15 * user_correction_flag
                   + 0.05 * min(warning_log_lines, 5) / 5,
                   0.0, 1.0)

Storage
-------
Every flagged run is appended as one JSON object per line to
``near_miss_events.jsonl`` (never ``failure``), carrying the run's identity,
the fired anomalies, and the combined severity:

    {"ts": "...", "run_id": "...", "task_type": "...", "task