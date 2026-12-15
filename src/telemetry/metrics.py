Task telemetry: per-task metrics, emitted as JSON lines and rolled up daily.

Replaces the old binary success/failure counter with a graded outcome record.
Every completed task appends exactly one JSON line to
``data/metrics.jsonl`` (override with ``$TASK_METRICS_PATH``), is persisted to
the per-day shard ``metrics/daily/<date>.jsonl``, where ``<date>`` is the UTC
date of ``finished_at`` (override with ``$TASK_METRICS_DAILY_PATH``), is folded
into the long-lived columnar history ``metrics/history.parquet`` (override with
``$TASK_METRICS_HISTORY``), is written to the queryable trend store
``metrics/history.db`` (SQLite; override with ``$TASK_METRICS_DB``), is appended
to the flat task table ``metrics/tasks.parquet`` (override with
``$TASK_METRICS_PARQUET``), is written to the queryable trend store
``metrics/history.db`` (SQLite; override with ``$TASK_METRICS_DB``), is rolled
up once per UTC day into ``metrics/daily_<date>.json`` (override with
``$TASK_METRICS_DAILY_ROLLUP``), and — when it qualifies as a near-miss — is
also appended to ``metrics/near_misses.jsonl`` (override with
``$TASK_METRICS_NEAR_MISS_PATH``)::

    {
      "schema_version": 8,
      "task_id": "task-0187",
      "task_type": "refactor",
      "started_at": "2024-05-17T09:12:43.228090Z",
      "finished_at": "2024-05-17T09:12:44.512310Z",
      "latency_ms": 1284,
      "duration_ms": 1284,
      "prompt_tokens": 3120,
      "completion_tokens": 842,
      "tokens_used": 3962,
      "tokens_in": 3120,
      "tokens_out": 842,
      "output_bytes": 4821,
      "steps_completed": 5,
      "steps_expected": 6,
      "estimated_cost_usd": 0.0418,
      "cost_usd": 0.0418,
      "outcome": "unverified_success",
      "outcome_detail": "degraded_retry",
      "status": "success",
      "success": true,
      "first_attempt_success": false,
      "retry_count": 1,
      "fallback_used": false,
      "self_correction_count": 2,
      "self_consistency_score": 0.74,
      "self_reported_confidence": 0.68,
      "human_intervention_flag": false,
      "tool_calls": 6,
      "tool_call_count": 6,
      "tool_calls_count": 6,
      "cache_hit": false,
      "degraded": false,
      "degraded_success": true,
      "quality_score": 0.61,
      "output_validation_score": 0.87,
      "near_miss": true,
      "silent_failure": false,
      "silent_failure_reason": null,
      "task_signature": "9f2c1a7b4e",
      "verification_method": "schema_check",
      "verification_signal": {
        "kind": "assertion",
        "result": "pass",
        "judge": null,
        "score": 0.87
      },
      "verification_score": 0.87,
      "verifier_score": 0.87,
      "schema_valid": true,
      "error_class": null
    }

The record is deliberately wider than the old boolean.  Alongside the
outcome label it now carries ``latency_ms``, ``duration_ms``, ``prompt_tokens``,
``completion_tokens``, ``tokens_used``, ``output_bytes``, ``steps_completed`` /
``steps_expected``, ``tool_call_count``, ``retry_count``, ``fallback_used``,
``self_correction_count``, ``self_consistency_score``,
``self_reported_confidence``, ``human_intervention_flag``, ``cache_hit``, the
``degraded`` flag and a graded ``quality_score``, so that "did it work", "how
well did it work", "how long did it take", "what did it cost", "how much of the
plan was actually executed", "how much machinery did it burn" and "how much did
the task disagree with itself" are all answerable from one row.  ``prompt_tokens``
and ``completion_tokens`` are the canonical names; ``tokens_in`` / ``tokens_out``
are retained as aliases for existing readers, ``tokens_used`` is their sum, and
``tool_call_count`` aliases ``tool_calls`` / ``tool_calls_count``.  ``cost_usd``
aliases ``estimated_cost_usd``.  ``duration_ms`` aliases ``latency_ms`` and is
written by the same clock read, so the two can never disagree.  ``success`` is
the old boolean, kept for backward compatibility: it is true exactly when
``status`` is ``"success"``, and readers that have not migrated to the graded
``outcome`` label continue to read it unchanged.  ``first_attempt_success`` is
the narrower question the boolean cannot answer: it is true only when the task's
first attempt satisfied its verification signal, with no retry, no fallback and
no absorbed self-correction, so a task may be ``success: true`` and
``first_attempt_success: false`` at the same time.  It is written at the same
point as ``retry_count`` and is never inferred from it after the fact.
``degraded`` is true when the task completed but only via a fallback path — a
retry, a partial verification, or a judge override — and is set at the same
point as ``outcome_detail``.
``fallback_used`` is the narrow, non-graded half of that: true only when a
designated fallback path actually ran (cached answer, reduced model, stubbed
tool, hand-written default), and it is set before the task returns so that the

``output_validation_score`` is the 0-1 grade produced by the existing output
validator (or the schema check, when no validator is registered for the task
type); it aliases ``verification_score`` when both come from the same check and
is written on every row, including failures, where it is ``0.0`` rather than
``null`` so that mean-score aggregations stay well defined.  ``degraded_success``
is the composite flag that pairs the old boolean with the new effort telemetry:
it is true exactly when ``success`` is true and either ``retry_count`` > 0 or
``output_validation_score`` < 0.8, and it is computed at write time from those
same fields, never back-filled.  It is the field the trend store is indexed on,
because it is the only one that separates "worked first time" from "worked, but
we paid for it".

All of these fields land in ``metrics/history.db`` alongside the existing
columns, so a window can be queried without touching the JSONL shards.  They
are surfaced by ``src/cli/report_commands.py: quality_report --window 7d``,
which prints p50 and p95 latency, mean ``retry_count``, mean
``output_validation_score`` and the top-5 slowest ``task_signature`` values over
the requested window.