"""
outcome_verifier.py

Independent post-task outcome verification.

Rationale
---------
A 100.0% success rate with 0 failures across 282 daily tasks over 7 days is
statistically more likely to indicate a *missing verification layer* than
genuine perfection. Trusting an executor's exit status alone conflates
"the process returned 0" with "the task actually did what it promised".

This module adds an `OutcomeVerifier` that runs *after* every task and
independently confirms completion:

  1. expected output artifacts / side effects are checked for existence
     (and freshness / non-emptiness),
  2. a task-type-specific assertion is run (file exists and is non-empty,
     HTTP 200 on the target, JSON-schema validation on structured output, ...),
  3. a three-valued result is emitted: `success` | `unverified` | `failed`.

`unverified` is a first-class state in `MetricsPipeline` and is surfaced on
`render_dashboard`, so the *true* success rate becomes measurable:

    naive_success_rate      = success / all
    verified_success_rate   = success / (success + failed)
    verification_coverage   = (success + failed) / all
    unverified_rate         = unverified / all          <-- the blind spot

A perfect-looking `naive_success_rate == 1.0` with `failed == 0` is explicitly
flagged on the dashboard as "verification gap" rather than celebrated.

Graded outcome scoring
----------------------
A binary success flag hides everything that happened *on the way* to the
result: tools that errored and were retried, steps that were redone, slow
runs, assertions that were skipped. `OutcomeGrader` replaces the binary flag
with a five-valued `OutcomeGrade`:

    full_success        verified, clean, on time
    success_with_retry  verified, but only after a retry/redo event
    partial_success     verified, but with recovered tool errors, slow
                        latency, or partially-skipped assertions
    degraded            no decisive verification evidence, or catastrophic
                        latency; "it may have worked, we cannot prove it"
    failure             verification failed, or tool-error ceiling breached

The grade is derived