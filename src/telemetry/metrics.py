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
``metrics/history.db`` (SQLite; override with ``$TASK_METRICS_DB``), and — when
it qualifies as a near-miss — is also appended to
``metrics/near_misses.jsonl`` (override with ``$TASK_METRICS_NEAR_MISS_PATH``)::

    {
      "schema_version": 7,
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
      "quality_score": 0.61,
      "near_miss": true,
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
``outcome`` label continue to read it unchanged.  ``degraded`` is true when the
task completed but only via a fallback path — a retry, a partial verification,
or a judge override — and is set at the same point as ``outcome_detail``.
``fallback_used`` is the narrow, non-graded half of that: true only when a
designated fallback path actually ran (cached answer, reduced model, stubbed
tool, hand-written default), and it is set before the task returns so that the
fallback rate can be computed without re-reading ``outcome_detail``.
``output_bytes`` is the size of the artifact the task produced, measured after
normalization and before any diffing step, and is zero for tasks that produce no
artifact.
``self_consistency_score`` is a 0–1 agreement score between the task's own
result and a re-run of its verification signal; it is computed at write time
from the two verification results and is ``null`` when verification ran only
once.  ``self_reported_confidence`` is the 0–1 confidence the task reported for
itself before verification ran, taken from the model's own confidence field when
one is emitted and otherwise from the same normalization applied to
``quality_score``; unlike ``quality_score`` it is never recomputed after the
fact, which is what makes the gap between the two usable as a calibration
signal.  ``self_correction_count`` counts in-task corrections that never
surfaced as a task-level retry (re-parsed output, re-issued tool call with
amended arguments, a rewritten patch before commit); it is incremented by the
same call sites that emit a retry event but only when the retry is absorbed
inside the task.  ``human_intervention_flag`` is a boolean set when the task
pauses for, or is resumed by, a person — an approval prompt, a manual override
of a verification verdict, or a hand-edit of the produced artifact.
``steps_completed`` and ``steps_expected`` are taken from the plan the task was
dispatched with, and are written even when the task aborts early.  All of the
new fields are copied from values already computed during the task; none is
re-derived at write time, with the single exceptions of ``quality_score`` and
``self_consistency_score``, which are pure functions of fields already