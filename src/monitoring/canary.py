monitoring/canary.py — failure-path self-test ("canary") for the agent runtime.

The canary exists to prove that the failure path is still wired up correctly.
Happy-path smoke tests go green when everything works; they say nothing about
whether error classification, timeout enforcement, or tool dispatch failures
are still being *recorded*.  When those subsystems rot, the canary is what
notices.

Every 15 minutes the canary runs a fixed, deterministic suite of three probe
tasks:

  1. ``probe.tool-calling``   -> a well-formed tool call that must return a
                                 payload of the declared shape
  2. ``probe.long-context``   -> a long-context summarisation call that must
                                 return a truncated, shape-conformant result
  3. ``probe.malformed-input``-> a malformed tool call that must be rejected
                                 by the schema validator
                                 (``SchemaViolationError``)

Each probe declares its own expected *output shape* (and, for the
malformed-input probe, its expected error class).  A probe "passes" when the
observed payload matches that shape, or — for negative probes — when the task
fails with the expected error class.  A canary run is *green* only when every
probe passes.

Two consecutive mismatching runs are an alert condition: the runner writes
``.ledger/canary_alert.json`` and emits a notification through the configured
hook (stderr by default).  The first mismatch only bumps the streak counter.

The probe definitions live in ``canary/probes.yaml`` so they are
version-controlled and editable without code changes; the suite falls back to
``DEFAULT_PROBES_YAML`` when that file is absent.

Daily synthetic self-test
-------------------------

On top of the probe suite, a *scheduled self-test* injects five known-outcome
synthetic tasks through the real execution path once every 24 hours
(``SELF_TEST_INTERVAL_SECONDS``), so that the success detector itself is
exercised against ground truth rather than only against shape assertions:

  1. ``self-test.passing``          -> must be classified ``SUCCESS``
  2. ``self-test.bad-input``        -> must be classified ``BAD_INPUT``
  3. ``self-test.timeout``          -> must be classified ``TIMEOUT``
  4. ``self-test.empty-result``     -> must be classified ``EMPTY_RESULT``
  5. ``self-test.malformed-payload``-> must be classified ``MALFORMED_PAYLOAD``

Each task is executed exactly as a real task would be (same dispatcher, same
timeout enforcement, same schema validation); only the *expected* verdict is
supplied up front.  The success detector's classification is then compared
against that expectation.  Any mismatch raises an alert and flips
``monitoring.self_test.status`` to ``DEGRADED``; a fully agreeing run leaves
the status ``HEALTHY``.  Every self-test run is appended as one JSON object
per line to ``metrics/canary.jsonl`` and the current status is surfaced in the
dashboard header next to the probe-suite verdict.

Synthetic known-answer probe runner
-----------------------------------

The scheduled self-test above only runs once a day, which leaves a long blind
spot in which the failure detector can rot unnoticed.  A second runner —
``SyntheticProbeRunner`` — closes that gap by executing five predefined
*known-answer* tasks on the same cadence as the probe suite (every 15 minutes,
``CANARY_INTERVAL_SECONDS``) and additionally once on scheduler start, before
the first real task is admitted, so a broken detector is caught before it can
swallow live work.

The five known-answer tasks are deterministic and carry an exact expected
output (not merely an expected shape):

  1. ``synthetic.echo-exact``      -> deterministic payload, expected byte-exact
                                      echo of the input
  2. ``synthetic.classify-bad``    -> malformed argument, expected
                                      ``BAD_INPUT`` verdict and error code
  3. ``synthetic.classify-timeout``-> task that overruns its declared budget,
                                      expected ``TIMEOUT`` verdict
  4. ``synthetic.classify-empty``  -> tool returning an empty payload,
                                      expected ``EMPTY_RESULT`` verdict
  5. ``synthetic.classify-malformed`` -> tool returning an unparseable body,
                                      expected ``MALFORMED_PAYLOAD`` verdict

Each task is fed the same deterministic input on every run, so the expected
output is an exact value rather than a range: a probe passes only when the
observed verdict *and* the observed payload match the recorded expectation
character for character.  Results are appended to ``metrics/canary.jsonl`` as
one JSON object per line (``{"runner": "synthetic", "probe": ..., "verdict":
..., "expected": ..., "pass": ..., "ts": ...}``), sharing the file with the
daily self-test so a single reader can reconstruct the whole history.

Failure handling
----------------

If any known-answer probe fails, the runner:

  * emits a ``failure_detection_broken`` alert through the configured hook
    (stderr by default) and writes it to ``.ledger/canary_alert.json`` with
    ``kind: "failure_detection_broken"``, the failing probe name, the expected
    and observed verdicts, and the timestamp;
  * raises the global ``FAILURE_DETECTION_BROKEN`` flag, which stays set until
    a subsequent run passes all five probes.

While that flag is set, dashboards suppress the "0 failures" reporting line:
a zero-failure line would be actively misleading, because the detector that
produces the count is the thing that is broken.  The dashboard header instead
shows ``failure detection: BROKEN (last good run <ts>)`` until the flag clears.

Reporting
---------

``canary report`` prints a human-readable summary of the synthetic runner:
the probe pass rate over the trailing window (default: the last 96 runs, i.e.
24 hours at a 15-minute cadence), a per-probe breakdown of passes/failures,
the timestamp of the last failure, whether ``FAILURE_DETECTION_BROKEN`` is
currently set, and the path of the JSONL log.  ``--json`` emits the same
information as a single machine-readable object for tooling.

Failure-detector self-test
--------------------------

Shape assertions