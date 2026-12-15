# Task Execution Rules

## Post-Execution Verification

Every task must emit a structured verdict before it may be counted as a success:

```
{passed: bool, confidence: float, evidence: str}
```

- `passed` — boolean outcome of the task's own success criteria.
- `confidence` — float in [0.0, 1.0] expressing the task's certainty in its verdict.
- `evidence` — string citing the observable artifact, log, or output supporting the verdict.

A task that completes without emitting a verdict is recorded as `unverified`, not `success`. Absence of a verdict is never treated as implicit success.

## Unverified Rate Flagging

Any task type whose unverified rate exceeds 20% is flagged in the daily report and routed to the human review queue.