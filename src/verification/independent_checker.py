```markdown
# Task Success Policy

## Independent Verification Gate

Self-graded success is not accepted. A task is not considered successful because the
executor reported it as successful.

**Rule:** before a task is marked `success`, a separate verifier pass must confirm the
observable outcome. The verifier:

- runs under a **different prompt** than the executor's,
- has **no access to the executor's reasoning trace**, plan, or self-assessment,
- inspects only externally observable state.

### Acceptance checks

The verifier confirms at least the checks that apply to the task's claimed outcome:

| Claimed outcome | Verification check |
|---|---|
| File written / edited | File exists at the stated path and parses under the stated format |
| Service or endpoint change | HTTP 200 on the stated endpoint |
| Code change | Test suite exits 0 |
| Structured output produced | Output validates against the declared schema |
| Patch or migration | Diff applies cleanly |

If the applicable check fails, the task is recorded as `failed`, not `success`.

## Task tagging

Every completed task carries one of three tags:

- `verified: true` — the verifier pass ran and all applicable checks passed.
- `verified: false` — the verifier pass ran and at least one applicable check failed.
- `verified: unverifiable` — no verifier pass ran, or the claimed outcome has no
  observable check available.

**Only `verified: true` counts toward the success rate.** Tasks tagged
`verified: false` and `verified: unverifiable` are excluded from the numerator and
reported separately so that an unverified backlog is visible rather than silently
counted as success.

## Configuration

```
verification.mode = off | sample | always
```

- `off` — no verifier pass is run. All completed tasks are tagged
  `verified: unverifiable`, and no success rate is reported.
- `sample` — a verifier pass runs on a fraction of completed tasks, selected at random.
- `always` — a verifier pass runs on every completed task.

### Sample rates

Under `verification.mode = sample`:

- **0.20** default sample rate for low-risk tasks.
- **1.0** for tasks that touch writes, deploys, or external side effects.

The 1.0 rate is not a sample rate but a mandatory-verification override: any task
classified as high-risk is verified regardless of mode, including when
`verification.mode = off`.

## Reporting

Reports must state, per period:

1. `verified: true` count and the resulting success rate,
2. `verified: false` count with the failing check for each,
3. `verified: unverifiable` count, split by whether verification was skipped by
   configuration or was not possible.
```