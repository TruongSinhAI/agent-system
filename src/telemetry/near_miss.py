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
bare percentage: it prints ``Success rate: 100.0% (near-misses: N)`` so that a
clean-looking day still carries its soft-anomaly count.

This module adds a near-miss detector that scores every task on the
degradation signals below, writes one KB record per near-miss run with
``outcome='near_miss'``, and surfaces the count in the daily digest.  The
detector is exposed as ``src/telemetry/near_miss.py:scan(window='7d') ->
list[NearMiss]``.  Thresholds are controlled by a ``--sensitivity`` flag
(``low`` / ``med`` / ``high``) and the calibrated thresholds are persisted to
``config/telemetry.yaml``.

Public API
----------
    src/telemetry/near_miss.py

        def scan(window: str = '7d') -> list[NearMiss]

``scan`` reads the telemetry window (default 7 days), computes the per-
``task_signature`` rolling medians over that window, evaluates the three
near-miss conditions, and returns one ``NearMiss`` per flagged run ordered by
descending ``severity``.  Each returned record is also appended to the KB with
``outcome='near_miss'``.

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
                       (``output_length_ratio`` = observed / expected) and
                       against the trailing per-type median output length.
``tool_errors``        tool calls that returned an error which the run then
                       swallowed (error not propagated, run still SUCCESS).
``warning_log_lines``  count of warning-level log lines emitted by the run.
``self_critique``      0-5 quality score from a cheap LLM judge, computed on a
                       10% sample of runs (``NEAR_MISS_CRITIQUE_SAMPLE_RATE``);
                       unsampled runs carry ``null``.

Near-miss conditions
--------------------
An entry is flagged as a near miss when **any** of the following fires; the
conditions are OR-ed, so a single tripped signal is enough:

    DURATION_VS_MEDIAN   duration_ms > 2x the 7-day rolling median duration
                         for that ``task_signature``.
    RETRY                retry_count > 0 — the run retried at all, even
                         though it reported SUCCESS.
    TOOL_CALL_SPRAWL     tool_call_count > 1.5x the 7-day rolling median
                         tool_call_count for that ``task_signature``.

Each fired condition is recorded as an independently tagged anomaly in the
record's ``anomalies`` list.  The remaining signals below are recorded as
annotations for triage but do not, on their own, flip the near-miss decision:

    SHORT_OUTPUT          output_length < 20% of the per-task-type median
                          output length (truncated or empty-but-successful
                          payload).
    SWALLOWED_TOOL_ERROR  any tool call in the run returned an error that was
                          not propagated to the caller.
    TRUNCATION_RISK       output_token_count within 5% of the model max, i.e.
                          output_token_count >= 0.95 * model_max_output_tokens.
    WARNING_LINES         warning_log_lines > 0 — any warning-level log line
                          emitted by the run.

A run is a near miss when at least one of the three conditions above fires
(``NEAR_MISS_MIN_SIGNALS`` is configurable).  Each near miss carries a
``severity`` score in ``[0, 1]`` derived from the weighted magnitude of every
signal that fired, so that a 3x-median-latency run with a retry is ranked above
a bare retry:

    severity = clamp(0.20 * min(retry_count, 5) / 5
                   + 0.35 * min(duration_ratio / 2.0, 1.0)
                   + 0.30 * (1.0 - output_length_ratio)
                   + 0.25 * min(swallowed_tool_errors, 3) / 3
                   + 0.10 * truncation_flag
                   + 0.05 * min(warning_log_lines, 5) / 5,
                   0.0, 1.0)

KB emission
-----------
Every flagged run is written to the knowledge base as a record with
``outcome='near_miss'`` (never ``failure``), carrying the run's identity, the
fired anomalies, and the combined severity:

    {"ts": "...", "run_id": "...", "task_type": "...", "task