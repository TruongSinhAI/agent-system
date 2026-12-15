Task telemetry: per-task metrics, emitted as JSON lines and rolled up daily.

Replaces the old binary success/failure counter with structured collection.
Every completed task appends exactly one JSON line to
``logs/metrics.jsonl`` (override with ``$TASK_METRICS_PATH``)::

    {
      "schema_version": 2,
      "task_id": "task-0187",
      "task_type": "refactor",
      "started_at": "2024-05-17T09:12:43.228090Z",
      "finished_at": "2024-05-17T09:12:44.512310Z",
      "latency_ms": 1284,
      "tokens_in": 3120,
      "tokens_out": 842,
      "estimated_cost_usd": 0.0418,
      "outcome": "degraded_retry",
      "status": "failure",
      "retry_count": 1,
      "tool_calls": 6,
      "verification_method": "schema_check",
      "verifier_score": 0.87,
      "schema_valid": true,
      "error_class": "verifier_rejected"
    }

Timing is captured as two timestamps, ``started_at`` and ``finished_at``
(both UTC, ISO-8601), with ``latency_ms`` derived as their difference and
stored alongside for convenience.  The timestamps are authoritative: if
``finished_at`` is missing (process killed mid-task) ``latency_ms`` is
``null`` rather than a fabricated zero.  ``tokens_in`` / ``tokens_out`` are
the prompt and completion token totals across all attempts, and
``estimated_cost_usd`` is derived from those counts using the current rate
table at write time -- it is an estimate, never recomputed on read.

``retry_count`` counts retries *after* the first attempt, and ``tool_calls``
counts every tool invocation across all attempts (renamed from the former
``tool_call_count``, which counted only the final attempt).

``verification_method`` is a :class:`VerificationMethod` enum recording how
the artifact was judged:

* ``ASSERTION``      -- an explicit assertion/test passed.
* ``SCHEMA_CHECK``   -- payload validated against its per-task-type schema.
* ``HUMAN``          -- a human reviewed and signed off.
* ``SELF_REPORTED``  -- no independent check; the task declared its own
                        success.

``SELF_REPORTED`` is treated as unverified: it caps ``verifier_score`` at
0.5 and forces ``outcome`` to at most ``PARTIAL``, so a task cannot report
``SUCCESS`` purely on its own say-so.

``outcome`` is a 5-level :class:`TaskOutcome` enum that replaces the previous
binary flag:

* ``SUCCESS``          -- artifact produced, independently verified, no retries.
* ``PARTIAL``          -- artifact produced but incomplete/low verifier score.
* ``DEGRADED_RETRY``   -- succeeded only after one or more retries.
* ``SILENT_FAILURE``   -- no exception raised, yet the payload was empty,
                          ``None``, or failed its per-task-type validator.
* ``HARD_FAILURE``     -- an exception escaped the task.

``status`` is retained as a derived, coarse-grained ``"success"`` /
``"failure"`` projection so existing dashboards keep parsing.  ``error_class``
is ``null`` on success and a stable, low-cardinality class otherwise (see
``KNOWN_ERROR_CLASSES``).

Three dimensions are recorded per task: latency (reported as