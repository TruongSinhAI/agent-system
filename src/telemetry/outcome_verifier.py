outcome_verifier.py

Independent post-task outcome verification.

Rationale
---------
A 100.0% success rate with 0 failures across 444/444 daily tasks over 7 days is
statistically more likely to indicate a *missing verification layer* than
genuine perfection. The current `success` flag is effectively "no exception
escaped", which conflates "the process returned 0" with "the task actually did
what it promised".

Binary success is replaced by a layered outcome model. Every task record now
carries three independent fields, all of which are emitted to the metrics log
and surfaced on `render_dashboard`:

    execution_status    completed | errored | timeout
                        (what the runtime observed -- unchanged semantics)

    verification_status verified | unverified | contradicted
                        (what an independent post-task assertion hook concluded)

    quality_score       float, 0.0..1.0
                        (cheap heuristic quality of the produced output)

`verification_status` is computed by a post-task assertion hook that runs
*after* the executor has finished and re-derives the verdict from scratch:

  1. expected output artifacts / side effects are checked for existence
     (and freshness / non-emptiness),
  2. a task-type-specific assertion is run (file exists and is non-empty,
     HTTP 200 on the target, JSON-schema validation on structured output, ...),
  3. a three-valued result is emitted: `verified` | `unverified` | `contradicted`.

`contradicted` means the executor reported `completed` while the assertion hook
positively found evidence of failure (missing artifact, schema mismatch, HTTP
non-200, refusal marker). `unverified` means no decisive evidence was available
-- the assertion was skipped, timed out, or is inapplicable. Neither is folded
into success.

Quality heuristics
------------------
`quality_score` is produced by cheap checks that do not require re-running the
task:

  - output is non-empty (size floor),
  - output passes the declared schema / format check,
  - output contains no refusal or truncation markers -- specifically
    "I could not", "I'm unable to", "I cannot complete", a dangling partial
    line, or a sentinel-free tail -- and stays under the size ceiling,
  - the expected artifact exists on disk (fresh, newer than the task start
    timestamp) or the declared endpoint returns HTTP 200.

Each check contributes a weight; the weighted agreement becomes `quality_score`.
A missing or unverifiable artifact drags the score down rather than raising a
flag, so a task can be `verified` with a low score, or `unverified` with a high
score -- the two axes are deliberately independent.

Independent success-criteria re-check
-------------------------------------
Exit code 0 is NOT sufficient evidence of completion. Every completed task
carries a declared success criteria block, and the assertion hook re-checks
that block from scratch rather than inheriting the executor's verdict. For
each completed task it runs three probes:

  (a) output schema / shape validation -- the declared output contract is
      re-parsed and checked for the expected keys, types, row/column count,
      and envelope shape; a structurally wrong payload yields
      `verification_status = contradicted` even if the process exited cleanly;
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

Each probe returns a per-check verdict and a weight. The probes are combined
into `verification_status` and `quality_score`, which are written back onto
*every* task record:

    verification_status: str  # verified | unverified | contradicted
    quality_score: float      # 0.0..1.0, weighted heuristic agreement,
                              # discounted by skipped, timed-out, or
                              # inapplicable probes

`quality_score` is deliberately not a boolean: a task whose artifact exists but
whose schema probe timed out is `unverified` with a reduced `quality_score`,
which keeps it out of the "silently broken" bucket without letting it inflate
the headline number.

Metrics log and dashboard
-------------------------
All three fields are emitted on every metrics-log line, alongside the task id,
duration, and retry count:

    {"task_id": ..., "execution_status": "completed",
     "verification_status": "unverified", "quality_score": 0.42, ...}

`unverified` is surfaced as its own counter rather than being folded into
success:

    execution