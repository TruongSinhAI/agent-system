outcome_verifier.py

Independent post-task outcome verification.

Rationale
---------
A 100.0% success rate with 0 failures across 444/444 daily tasks over 7 days is
statistically more likely to indicate a *missing verification layer* than
genuine perfection. The current `success` flag is effectively "no exception
escaped", which conflates "the process returned 0" with "the task actually did
what it promised".

A boolean is also the wrong shape for the honest answer. There are three
distinct claims that can be made about a finished task, and collapsing them
into one flag destroys the distinction that matters most: whether anyone
independently checked.

Boolean `success` is replaced by a three-tier graded outcome. Every task record
now carries an `outcome` field, all of which are emitted to the metrics log and
surfaced on `render_dashboard`:

    outcome                 verified_success | self_reported_success | unverified

                            verified_success
                                post-condition asserted programmatically

                            self_reported_success
                                model/agent said it succeeded, no independent
                                check was performed or was applicable

                            unverified
                                no decisive evidence in either direction
                                (executor errored/timed out, or the probe could
                                not reach a conclusion and there is no
                                self-report to fall back on)

Each record additionally carries the provenance of the verdict:

    execution_status    completed | errored | timeout
                        (what the runtime observed -- unchanged semantics)

    verification_method str
                        the probe that decided the outcome
                        (file_parse | schema_probe | test_suite | diff_nonempty
                         | none | not_backfillable)

    confidence          float, 0.0..1.0
                        how much the probe result should be trusted; 0.0 when
                        no probe ran

`self_reported_success` is deliberately *not* folded into success. It is the
residue of every task where the only evidence is the executor's own claim, and
it is reported as its own counter so the headline number cannot be inflated by
unverified claims.

verify(task) hook
-----------------
A `verify(task)` hook is invoked after every task, once the executor has
returned and before the record is written to the metrics log. It re-derives the
verdict from scratch rather than inheriting the executor's, and runs the
task-type-specific post-condition check:

  - file / artifact tasks -- the declared output path exists, is non-empty, and
    *parses* (JSON/YAML/CSV load cleanly, or the declared format check passes);
  - API / endpoint tasks -- the endpoint returns the expected schema
    (HTTP 200 plus the declared keys and types);
  - code / build tasks -- the declared test suite passes;
  - diff / patch tasks -- the diff is non-empty and applies cleanly.

The hook writes two fields back onto *every* task record:

    verification_method: str   # which probe decided the outcome
    confidence: float          # 0.0..