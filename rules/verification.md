# Task Outcome Contract

## 1. Purpose

This section replaces the prior implicit rule — *a task is considered to have succeeded if the executor returned without raising an exception* — with an explicit, auditable, evidence-gated outcome contract. Absence of an exception is no longer evidence of success; it is only evidence that execution terminated. Success must be demonstrated by evidence, and the evidence must be recorded on the result itself.

## 2. Required Pre-Execution Field: `acceptance_check`

Every task MUST declare an `acceptance_check` field **before** execution begins. A task without a populated `acceptance_check` MUST be rejected at dispatch time and MUST NOT be handed to an executor.

The field describes, in terms a verifier can evaluate without re-deriving intent, how success will be established. It MUST specify:

- **`criterion`** — the observable condition that constitutes success (an artifact, a state change, a measured value, a passing test, a reviewed diff).
- **`method`** — how the criterion is evaluated (command to run, assertion to evaluate, artifact to inspect, human review step).
- **`subgoals`** — the enumerated list of independently verifiable subgoals the task is expected to satisfy. Each subgoal is a boolean-checkable item. This list is the basis for PARTIAL determination.
- **`threshold`** — the minimum fraction or set of subgoals required for SUCCESS.

Example shape:

```yaml
acceptance_check:
  criterion: "All unit tests in tests/parser/ pass and output schema validates"
  method: "run: pytest tests/parser/ && validate_schema output.json"
  subgoals:
    - id: parse_fixtures
      check: "pytest tests/parser/fixtures pass"
    - id: emit_schema
      check: "output.json validates against schema.json"
    - id: no_regression
      check: "full suite pass rate >= baseline"
  threshold: "all"
```

`acceptance_check` is immutable for the duration of a task. If execution reveals the check was wrong, the task ends in FAILURE, UNVERIFIED, or PARTIAL and a corrected task is dispatched; the check is not retroactively edited to match what happened.

## 3. Required Result Field: `verification`

Every task result record MUST carry a `verification` field with the following three subfields. A result record missing `verification`, or carrying it with any subfield empty, MUST be rejected at write time and MUST NOT be persisted.

```yaml
verification:
  method: "pytest tests/parser/ && validate_schema output.json"
  evidence_ref: "artifacts/task-4821/verification.log"
  passed_at: "2024-05-17T09:41:22Z"
```

- **`method`** — the exact check that was run, matching the `acceptance_check.method` it was intended to satisfy.
- **`evidence_ref`** — a durable reference to the recorded evidence (log, artifact path, verifier report, HTTP transcript). A reference that cannot be re-opened and read is not evidence.
- **`passed_at`** — UTC timestamp of the evaluation that produced the evidence.

Self-report by the executor is not evidence. The `method` MUST be an automated check, an artifact inspection, or an independent second-pass verifier — never the executor's assertion that the work is done.

## 4. The Outcome States

### SUCCESS (evidence-gated)

A task may be marked `success` **only if** at least one of the following is true and is recorded under `verification`:

- **(a) An automated check passed** — test suite exit 0, lint clean, schema validation passing, or HTTP 2xx with the expected body assertion satisfied.
- **(b) A required output artifact exists on disk** — the artifact is present, non-empty, and parseable by its declared consumer.
- **(c) An independent second-pass verifier agent returns `pass`** — a verifier that did not perform the work, evaluating against `acceptance_check`.

A task that completes silently, returns a plausible result, raises no exception, or reports success in its own summary but cannot present one of the three forms of evidence above is **not** SUCCESS. Plausibility is not evidence.

Required artifacts on SUCCESS: the `verification` record, and confirmation that every subgoal in `subgoals` either passed or was explicitly scoped out before execution.

### UNVERIFIED

Any task that does not meet the evidence gate for SUCCESS MUST be marked `unverified` and routed to the `verification_backlog` queue. UNVERIFIED is not a failure and is not a success; it is a statement that no admissible evidence exists yet. The task MUST NOT be counted as complete, MUST NOT close a parent objective, and MUST NOT be treated as done on the strength of the executor's own report.

An UNVERIFIED result MUST still carry the `verification` field, populated with the `method` that was attempted (or the reason none was admissible) and an `evidence_ref` pointing to whatever output exists, even if that output is a failed-check log.

### PARTIAL

A task is PARTIAL when **some** but not all subgoals were met — including the case where the primary criterion failed but identifiable secondary subgoals were independently satisfied and are worth preserving.

PARTIAL is a distinct terminal state, not a synonym for "mostly succeeded." A PARTIAL result MUST enumerate:

- which subgoals were met, with the evaluation evidence for each;
- which subgoals were **not** met, each with the observed failure (error text, diff, missing artifact, failing assertion) rather than a bare label;
- what state the system was left in, so the next attempt starts from a known place rather than a half-applied change.

### FAILURE

A task is FAILURE when the acceptance check failed and no subgoal was independently satisfied in a way worth carrying forward — or when execution never reached a point where the check could be evaluated (crash before any artifact, dispatch rejection, missing `acceptance_check`).

## 5. Routing

| Outcome | Route |
|---|---|
| SUCCESS | Close the task. No reflection required. |
| UNVERIFIED | **`verification_backlog` queue.** Mandatory. |
| PARTIAL | **Reflection pipeline.** Mandatory. |
| FAILURE | Reflection pipeline. Mandatory. |

UNVERIFIED outcomes are routed to the `verification_backlog` queue **instead of being marked success**. Entries in that queue are worked by an independent second-pass verifier, which either produces admissible evidence and promotes the task to SUCCESS, or rejects it — at which point it is re-routed as PARTIAL or FAILURE depending on what the evidence shows. Backlog entries age; an entry that cannot be verified within the queue's retention window is re-routed as FAILURE rather than left open indefinitely.

PARTIAL outcomes are routed to the reflection pipeline **instead of being marked success**. They MUST NOT be recorded as completed, MUST NOT close a parent objective that depends on the unmet subgoals, and MUST NOT be silently retried in place.

The reflection pipeline receives the full PARTIAL record — met subgoals, unmet subgoals with evidence, and residual system state — and determines one of:

1. **Retry with correction** — dispatch a new task carrying the unmet-subgoal list as constraints, plus any fix to `acceptance_check` if the check itself was mis-specified.
2. **Decompose** — split the task so the unmet subgoals become their own tasks with their own acceptance checks.
3. **Re-scope** — explicitly narrow the objective, recording which subgoals were dropped and why. This is a deliberate decision with a written justification, not a default.
4. **Escalate** — surface to a human when the unmet subgoals indicate