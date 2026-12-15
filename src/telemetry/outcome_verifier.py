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

Independent success-criteria re-check
-------------------------------------
Exit code 0 is NOT sufficient evidence of completion. Every completed task
carries a declared success criteria block, and `OutcomeVerifier` re-checks
that block from scratch rather than inheriting the executor's verdict. For
each completed task it runs three probes:

  (a) output schema / shape validation -- the declared output contract is
      re-parsed and checked for the expected keys, types, row/column count,
      and envelope shape; a structurally wrong payload fails here even if the
      process exited cleanly;
  (b) expected-artifact existence check -- the side effect the task promised
      (file, DB row, message on the bus, HTTP 200 on the target, non-zero
      diff) is looked for directly, and must be fresh (newer than the task
      start timestamp) and non-empty;
  (c) cheap heuristic quality probe -- guards against "technically present,
      practically useless" artifacts: non-empty, non-truncated (no trailing
      partial line / sentinel-free tail / sane size floor and ceiling), and
      matching the task-type template (e.g. a report task must contain the
      expected section headers; a scrape must contain the expected record
      fields).

Each probe returns a per-check verdict and a weight; they are combined into
two fields written back onto *every* task record:

    verified_success: bool   # all required probes passed independently
    confidence: float        # 0.0..1.0, weighted probe agreement, discounted
                             # by skipped, timed-out, or inapplicable probes

`confidence` is deliberately not a boolean: a task whose artifact exists but
whose schema probe timed out is `verified_success: True` with a reduced
`confidence`, which keeps it out of the "silently broken" bucket without
letting it inflate the headline number.

Silent failures
---------------
The most damaging failure mode is a task that reports success while producing
nothing usable. `verified_success == False` on a task whose executor reported
`exit_code == 0` is a *silent failure*, and it is counted separately from
ordinary failures so it cannot be averaged away:

    silent_failure          # executor said OK, verifier said otherwise
    failed_tasks            # executor said OK or not, verifier said otherwise

`silent_failure` is a subset of `failed_tasks` and is emitted as its own
counter on every `MetricsPipeline` snapshot and on `render_dashboard`, next
to `unverified_rate`. A dashboard showing `failed_tasks == 0` alongside a
non-zero `unverified_rate` is reported as a verification gap, never as a
clean run.

Backfill
--------
The change is applied retroactively so historical figures are comparable to
new ones. The last 7 days of the 309 tasks are re-scored through the same
probes: for each record the declared success criteria are re-loaded, the
artifacts are re-checked for existence and freshness, and `verified_success`
and `confidence` are written back. This re-scores the current 100% figure --
tasks that were counted as successes purely on exit status are reclassified
as `silent_failure` or `unverified`, and the headline success rate is
recomputed as `verified_success_rate` over the re-scored window.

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