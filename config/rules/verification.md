# SilentFailureGuard

## Rule

A task may not be marked `success` unless **both** of the following hold:

- **(a) Artifact check** — the task's declared output artifact exists and is non-empty.
- **(b) Verification check** — at least one verification step ran and passed. Accepted verification steps:
  - exit code check
  - schema validation
  - output assertion

## Statuses

| Status | Condition |
|---|---|
| `success` | (a) and (b) both satisfied |
| `success_unverified` | (a) satisfied, (b) not satisfied — no verification step ran |
| `failure` | (a) not satisfied, or (b) ran and failed |

## Reporting

- The headline success rate counts **only** `success` tasks in the numerator and denominator.
- `success_unverified` tasks are **excluded** from the headline success rate.
- Verified and unverified counts are reported separately:
  - `verified_successes`
  - `unverified_successes`

## KB logging

- Every `success_unverified` task is logged to the KB as a **candidate for a new verification rule**.
- Log entry fields: task type, declared artifact, absence of verification step, occurrence count.
- Recurring unverified task types are surfaced for review so a verification rule can be authored and attached to that task type.