# Post-Task Verification Gate

## Problem

The reported 100% success rate (1053 tasks, 0 failures, 7 days) measures only "no exception thrown." A task that returns immediately, writes an empty file, or produces a no-op diff is currently counted as a success. This gate redefines success so that the metric reflects completed work, not merely completed execution.

## Gate definition

Every task, upon termination (success or exception), passes through a verification stage before its status is finalized.

### (a) Completion assertion — required, per `task_type`

Each `task_type` declares one or more assertions evaluated against the task's artifacts and result. A task with no declared assertion for its type fails the gate.

| `task_type` | Required assertion |
|---|---|
| `file_write` | Target path exists, is a regular file, and size > 0 bytes |
| `file_edit` | File contents differ from the pre-task snapshot, and the diff is non-trivial (≥ 1 changed line, not whitespace-only) |
| `api_call` | Response status is 2xx and body contains every key listed in `expected_keys` |
| `shell_command` | Exit code is 0 and stdout or the declared side-effect artifact is non-empty |
| `search` | ≥ 1 result returned and each result passes the relevance predicate |
| `aggregate` | Output record count > 0 and schema validation passes |

Assertions are declarative data, not code paths inside the task, so they cannot be skipped by an early return.

### (b) Self-scored confidence — required

After assertions run, the task emits a confidence score in `[0, 1]` written to the task record as `confidence`. The score reflects the task's own estimate that the assertion set fully covers the intended outcome. A task that cannot produce a score is treated as `0.0`.

### (c) Reclassification

Final status is derived, not self-reported:

```
status = "success"     if all assertions pass AND confidence >= 0.7
status = "unverified"  if any assertion is missing, OR confidence < 0.7
status = "failed"      if any assertion evaluates false, OR an exception was raised
```

`unverified` is a distinct terminal state. It is not folded into `success`, and it is not folded into `failed`: the work may well have been correct, but it was not proven correct.

## Task record additions

```json
{
  "task_id": "...",
  "task_type": "file_edit",
  "status": "unverified",
  "raw_status": "success",
  "confidence": 0.55,
  "assertions": [
    { "kind": "diff_non_trivial", "passed": true, "detail": "3 lines changed" }
  ],
  "gate_reason": "confidence 0.55 < 0.7"
}
```

`raw_status` preserves the pre-gate outcome (exception-or-not) so the two rates can be compared.

## Reporting

Both rates are reported for every window, always together:

- **Raw success rate** — tasks with no exception, over total tasks.
- **Verified success rate** — tasks with `status == "success"`, over total tasks.
- **Unverified rate** — tasks with `status == "unverified"`, over total tasks.

Under the current 7-day window this yields a raw rate of 100.0% (1053/1053) and a verified rate that can only be computed once the gate is live; the 1053 historical tasks carry no assertions or confidence values and are reported as `unverified` by default rather than back-filled as successes.