# Task Outcome Contract

## 1. Purpose

This section replaces the prior implicit rule — *a task is considered to have succeeded if the executor returned without raising an exception* — with an explicit, auditable three-state outcome contract. Absence of an exception is no longer evidence of success; it is only evidence that execution terminated.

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

`acceptance_check` is immutable for the duration of a task. If execution reveals the check was wrong, the task ends in FAILURE or PARTIAL and a corrected task is dispatched; the check is not retroactively edited to match what happened.

## 3. The Three States

### SUCCESS

The task is SUCCESS **only if** its `acceptance_check.criterion` was evaluated and passed. A task that completes silently, returns a plausible result, or raises no exception but whose acceptance check was not run, or was run and failed, is not SUCCESS.

Required artifacts on SUCCESS: the evaluation record (command/assertion, output, timestamp), and confirmation that every subgoal in `subgoals` either passed or was explicitly scoped out before execution.

### PARTIAL

A task is PARTIAL when **some** but not all subgoals were met — including the case where the primary criterion failed but identifiable secondary subgoals were independently satisfied and are worth preserving.

PARTIAL is a distinct terminal state, not a synonym for "mostly succeeded." A PARTIAL result MUST enumerate:

- which subgoals were met, with the evaluation evidence for each;
- which subgoals were **not** met, each with the observed failure (error text, diff, missing artifact, failing assertion) rather than a bare label;
- what state the system was left in, so the next attempt starts from a known place rather than a half-applied change.

### FAILURE

A task is FAILURE when the acceptance check failed and no subgoal was independently satisfied in a way worth carrying forward — or when execution never reached a point where the check could be evaluated (crash before any artifact, dispatch rejection, missing `acceptance_check`).

## 4. Routing

| Outcome | Route |
|---|---|
| SUCCESS | Close the task. No reflection required. |
| PARTIAL | **Reflection pipeline.** Mandatory. |
| FAILURE | Reflection pipeline. Mandatory. |

PARTIAL outcomes are routed to the reflection pipeline **instead of being marked success**. They MUST NOT be recorded as completed, MUST NOT close a parent objective that depends on the unmet subgoals, and MUST NOT be silently retried in place.

The reflection pipeline receives the full PARTIAL record — met subgoals, unmet subgoals with evidence, and residual system state — and determines one of:

1. **Retry with correction** — dispatch a new task carrying the unmet-subgoal list as constraints, plus any fix to `acceptance_check` if the check itself was mis-specified.
2. **Decompose** — split the task so the unmet subgoals become their own tasks with their own acceptance checks.
3. **Re-scope** — explicitly narrow the objective, recording which subgoals were dropped and why. This is a deliberate decision with a written justification, not a default.
4. **Escalate** — surface to a human when the unmet subgoals indicate a blocked dependency, a wrong assumption, or a cost/benefit judgment above the executor's authority.

The distinction that matters: under the old rule, a partially-correct task entered the system as a success and its gaps were invisible until something downstream broke. Under this contract, PARTIAL is the state that says *this is incomplete, here is exactly where, and here is what we do about it.*