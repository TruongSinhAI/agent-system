```markdown
# Task Verification Policy

## Verification States

Every task is classified by the verifier into exactly one of three states.
Binary pass/fail classification has been retired.

| State | Definition |
|-------|------------|
| **PASS** | The task produced an explicit success assertion, and that assertion was met. |
| **UNVERIFIED** | No success assertion was available, or the task returned a result the verifier cannot inspect. The task returned without error, but the outcome was never checked. |
| **FAIL** | The task produced an explicit success assertion, and that assertion was not met, or the task returned an error. |

## Rules

1. **PASS requires evidence.** A task may only be marked PASS when an explicit
   success assertion exists and evaluates true. Absence of an error is not
   evidence of success.
2. **Uninspectable results are UNVERIFIED.** Any task returning a result the
   verifier cannot inspect — malformed output, unrecognized schema, opaque or
   non-machine-readable return value, missing assertion, or any other case where
   the outcome cannot be checked — is logged as **UNVERIFIED**, never as PASS.
3. **Silence is not success.** A task that returns without raising an error but
   with no available assertion is UNVERIFIED. It must not be counted toward
   verified tasks.
4. **UNVERIFIED is actionable.** UNVERIFIED tasks are queued for assertion
   coverage work; they are not silently accepted.

## Metric: `verification_coverage`

```
verification_coverage = verified_tasks / total_tasks
```

Where:

- `verified_tasks` = tasks classified PASS or FAIL (i.e. tasks whose outcome was
  actually checked by the verifier)
- `total_tasks` = all tasks executed in the reporting window, including
  UNVERIFIED tasks

`verification_coverage` measures how much of the workload the verifier can
actually attest to. A high pass rate with low `verification_coverage` indicates
unexamined risk, not healthy output.

## Daily Reports

Daily reports must surface, at minimum:

- `verification_coverage` (percentage, with trend vs. prior day)
- Task counts by state: PASS, UNVERIFIED, FAIL
- Total task count
- Top contributors to UNVERIFIED (uninspected result types / missing assertions)

## Alerting

- **Alert if `verification_coverage` drops below 80%.**
- The alert must include the current coverage value, the threshold, the count of
  UNVERIFIED tasks, and the dominant cause of unverifiable results.
- Coverage below threshold blocks any claim of verified completion for the
  affected window until triaged.
```