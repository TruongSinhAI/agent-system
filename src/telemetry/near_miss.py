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
truncated outputs, and slow tails.  The daily summary therefore never prints a
bare percentage: it prints ``Success rate: 100.0% (near-misses: N)`` so that a
clean-looking day still carries its soft-anomaly count.

This module adds a near-miss detector that scores every task on the degradation
signals below, emits one record per anomaly to ``logs/near_miss.jsonl``, emits
a ``NearMiss`` event for each run that fired at least one signal to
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
                       (``output_length_ratio`` = observed / expected) and
                       against the trailing per-type median output length.
``tool_errors``        tool calls that returned an error which the run then
                       swallowed (error not propagated, run still SUCCESS).
``warning_log_lines``  count of warning-level log lines emitted by the run.
``self_critique``      0-5 quality score from a cheap LLM judge, computed on a
                       10% sample of runs (``NEAR_MISS_CRITIQUE_SAMPLE_RATE``);
                       unsampled runs carry ``null``.

Anomaly types
-------------
Each anomaly is scored independently and carries a stable ``anomaly`` tag:

    RETRY                 retry_count > 0 — the run retried at all, even
                          though it reported SUCCESS.
    LATENCY_P95           latency_ms > 2x the per-task-type p95 duration.
    SHORT_OUTPUT          output_length < 20% of the per-task-type median
                          output length (truncated or empty-but-successful
                          payload).
    SWALLOWED_TOOL_ERROR  any tool call in the run returned an error that was
                          not propagated to the caller.
    TRUNCATION_RISK       output_token_count within 5% of the model max, i.e.
                          output_token_count >= 0.95 * model_max_output_tokens.
    TOOL_CALL_SPRAWL      tool_call_count > 3x the trailing median for the
                          same task_type.
    WARNING_LINES         warning_log_lines > 0 — any warning-level log line
                          emitted by the run.

A run is a near miss when at least one anomaly fires (``NEAR_MISS_MIN_SIGNALS``
is configurable).  Each near miss carries a ``severity`` score in ``[0, 1]``
derived from the weighted magnitude of every anomaly that fired, so that a
3x-latency run with a retry is ranked above a bare retry:

    severity = clamp(0.20 * min(retry_count, 5) / 5
                   + 0.35 * min(latency_ratio / 2.0 - 1.0, 1.0)
                   + 0.30 * (1.0 - output_length_ratio)
                   + 0.25 * min(swallowed_tool_errors, 3) / 3
                   + 0.10 * truncation_flag
                   + 0.05 * min(warning_log_lines, 5) / 5,
                   0.0, 1.0)

Emission
--------
One JSON record is appended per anomaly to ``logs/near_miss.jsonl``:

    {"ts": "...", "run_id": "...", "task_type": "...",
     "task_signature": "...", "anomaly": "LATENCY_P95",
     "severity": 0.62, "detail": {"latency_ms": 41200, "p95_ms": 9800,
     "ratio": 4.2}}

The per-run aggregate (all anomalies that fired, plus the combined severity) is
additionally persisted as a ``NearMiss`` record in
``data/telemetry/near_misses.jsonl`` and is surfaced by
``kb stats --near-misses`` and by the weekly count.

Daily summary counter
---------------------
The daily summary carries a ``near-miss`` counter equal to the number of
near-miss runs for the day, and renders the success line as

    Success rate: 100.0% (near-misses: N)

instead of a bare ``Success rate: 100.0%``.  The counter is zero when no
anomaly fired; it is never omitted, so a 100% day is distinguishable from a
100% day with twelve retries.

Sensitivity flag
----------------
``--sensitivity`` selects the threshold set used by the detector:

    low   — only gross degradation; fewest events, highest precision.
    med   — default; balanced precision/recall.
    high  — catches subtle drift; more events, more false positives.

The flag scales the multiplier on each threshold (``RETRY`` is
sensitivity-independent and always fires), and the resolved values are written
back to ``config/telemetry.yaml`` under ``near_miss.thresholds`` so that the
detector, the rollup, and the alerting path all read the same calibrated
numbers:

    near_miss:
      sensitivity: med
      min_signals: 1
      duration_p95_multiplier: 2.0
      short_output_ratio: 0.20
      truncation_ratio: 0.95
      tool_call_median_multiplier: 3.0
      warning_log_lines: 1
      critique_sample_rate

Soft-failure detector (``soft_failure``)
---------------------------------------
A second, narrower pass runs alongside the anomaly scorer.  It fires only on
runs whose terminal status is SUCCESS and logs one ``soft_failure`` record per
tripped condition to ``metrics/soft_failures.jsonl``.  The four conditions are:

    RETRY          retries > 0 for the run.
    WALL_CLOCK     wall_clock exceeds the p95 of its ``task_type``.
    OUTPUT_CHECK   the returned output failed the cheap schema/length sanity
                   check (missing required keys, wrong type, or length outside
                   the per-``task_signature`` bounds).
    EMPTY_PAYLOAD  a tool call in the run returned an empty or zero-result
                   payload (``[]`` / ``{}`` / ``result_count == 0``) that the
                   run treated as a success.

Each record is tagged ``"type": "soft_failure"`` and lists every condition that
tripped, so a single run that retried *and* returned an empty payload produces
one record with two conditions rather than two records:

    {"ts": "...", "type":