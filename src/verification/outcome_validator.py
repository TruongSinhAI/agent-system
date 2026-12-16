# Task Execution & Outcome Verification

## 1. Overview

Every task executed by the runner is recorded on a trace with a declared set of **success criteria**. After a task is marked `successful` by the executor, a new **outcome verification layer** runs independently to confirm that the declared criteria actually hold. Verification results are written back to the trace; unverifiable tasks are flagged.

## 2. Trace schema additions

```json
{
  "task_id": "string",
  "status": "successful | failed | skipped",
  "success_criteria": {
    "output_files": ["path/to/artifact"],
    "api_calls": [{ "url": "string", "expect_status": "2xx" }],
    "expected_fields": ["field.a", "field.b"],
    "expect_exit_code": 0
  },
  "verification": {
    "verified": true | false | "unverified",
    "checked_at": "ISO-8601 timestamp",
    "checks": [
      { "type": "output_file", "target": "path/to/artifact", "passed": true, "detail": "exists, 4821 bytes" },
      { "type": "api_status",  "target": "GET /v1/runs",     "passed": true, "detail": "200" },
      { "type": "field",       "target": "field.a",          "passed": true, "detail": "present" },
      { "type": "exit_code",   "target": "exit",             "passed": true, "detail": "0" }
    ],
    "flag": null | "unverifiable" | "criteria_mismatch"
  }
}
```

## 3. Verification rules

Run after any task whose executor status is `successful`:

| Check | Pass condition |
|---|---|
| `output_file` | File exists at the declared path and size > 0 bytes |
| `api_status` | Response status code is in the 200–299 range |
| `field` | Declared field is present and non-null in the declared payload |
| `exit_code` | Process exit code equals the declared value (default `0`) |

- **`verified: true`** — all declared checks passed.
- **`verified: false`** — at least one declared check failed; the trace is flagged `criteria_mismatch`.
- **`verified: "unverified"`** — the task declared no checkable criteria, or the criterion could not be evaluated (missing artifact path, unreachable endpoint, no recorded payload). The trace is flagged `unverifiable`.

A task that fails verification is never silently promoted to success: it remains `successful` in the executor sense but is reported as **unconfirmed** downstream, and `unverified` traces are excluded from "confirmed completions" counts.

## 4. Performance report metric

Add to the report:

```
verify_rate = (traces with verified == true) / (traces with status == successful)
```

- Reported per run, per task type, and per agent.
- `unverified` traces are counted in the denominator, so unverifiable work drags the rate down.
- Target: **≥ 90%**.

## 5. Alerting

- Fire an alert when `verify_rate < 0.90` for a completed run or for any rolling 1-hour window.
- Alert payload includes: run id, current `verify_rate`, count of `false` and `unverified` traces, and the top failing check types.
- Alert severity: `warning` at 0.90–0.95, `critical` below 0.90.