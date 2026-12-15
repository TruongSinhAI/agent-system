"""
Outcome classification, composite scoring, and goal verification for the
scheduled task runner.

Why this module exists
----------------------
Historically the runner reported 318 tasks / 100.0% success / 0 failures over
7 days. That combination is statistically implausible for this workload and is
almost certainly one of:

  a) the failure detector is a no-op (never returns False),
  b) exceptions are swallowed somewhere between the task and the reporter, or
  c) "success" was defined as "no exception escaped", not "the goal was met".

This module fixes the reporting semantics and makes the detector itself testable:

  1. `TaskOutcome` — an explicit five-state enum. `partial` and `timeout` are
     currently *mapped* to success for backwards-compatible dashboards, but the
     mapping is isolated in `is_success()` and is the single place to change.
  2. `verify_goal()` — a per-task-type check that the declared output artifact
     exists and passes schema validation. Success is now a positive assertion,
     not the absence of an exception.
  3. `Signals` / `score_task()` — the legacy binary success flag is no longer
     the whole story. Every task is scored on four independent signals:

         (a) declared_status  — the legacy binary flag, kept for continuity
         (b) exit_ok          — process exit code / escaped exception check
         (c) validator        — schema/parse check on the produced artifact
         (d) retries          — a penalty when retry_count > 0

     and persisted per task as `outcome: {declared, verified, retries, score}`.
  4. `verify` is *not* a free variable: `score_task()` refuses to set
     `verified: true` unless the output validator actually ran and passed.
  5. `render_dashboard()` reports `success_rate` (legacy semantics) and
     `verified_rate` side by side, and logs a warning whenever the declared
     success rate is 100% while `verified_rate` is below 95%.
  6. `run_weekly_self_test()` — injects 3 known-bad canary tasks and asserts the
     detector flags all 3.