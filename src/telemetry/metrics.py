"""Task telemetry: per-task metrics, emitted as JSON lines and summarised weekly.

Replaces the old binary success/failure counter with structured collection.
Every completed task appends exactly one JSON line to
``metrics/tasks.jsonl`` (override with ``$TASK_METRICS_PATH``)::

    {
      "task_id": "task-0187",
      "task_type": "refactor",
      "timestamp": "2024-05-17T09:12:44.512310Z",
      "outcome": "degraded_retry",
      "status": "failure",
      "latency_ms": 1284,
      "token_in": 3120,
      "token_out": 842,
      "tool_call_count": 6,
      "retry_count": 1,
      "verifier_score": 0.87,
      "schema_valid": true,
      "error_class": "verifier_rejected"
    }

``outcome`` is a 5-level :class:`TaskOutcome` enum that replaces the previous
binary flag:

* ``SUCCESS``          -- artifact produced, schema-valid, no retries.
* ``PARTIAL``          -- artifact produced but incomplete/low verifier score.
* ``DEGRADED_RETRY``   -- succeeded only after one or more retries.
* ``SILENT_FAILURE``   -- no exception raised, yet the payload was empty,
                          ``None``, or failed its per-task-type validator.
* ``HARD_FAILURE``     -- an exception escaped the task.

``status`` is retained as a derived, coarse-grained ``"success"`` /
``"failure"`` projection so existing dashboards keep parsing.  ``error_class``
is ``null`` on success and a stable, low-cardinality class otherwise (see
``KNOWN_ERROR_CLASSES``).

Three dimensions are recorded per task: ``latency_ms`` (reported as
p50/p95/p99), ``retry_count``, and ``verifier_score`` -- a 0-1 confidence that
the emitted artifact is non-empty and schema-valid.

:class:`SilentFailureDetector` is what makes ``SILENT_FAILURE`` possible: it
flags any task