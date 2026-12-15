# Task Verification Rules

## 1. Success requires an explicit assertion

No task may be marked `success` until its output has passed a type-specific assertion. The assertion is evaluated against the task's own output artifact, not against the task's reported status.

| Output type | Required assertion | Pass condition |
|---|---|---|
| Structured output (JSON/YAML/table) | `schema_validate` | Output parses and validates against the declared schema; zero required-field or type violations. |
| File | `file_nonempty_parse` | File exists, size > 0 bytes, and passes a parse/open check for its declared format. |
| Command | `exit_code_zero` | Process exit code == 0 and no unhandled fatal signal recorded. |
| Generated text | `self_consistency` | Output satisfies its internal consistency contract (no unresolved placeholders, no contradictory claims against its own stated premises, length within declared bounds). |

## 2. Recording in the task record

Every task record must carry an `assertion` block:

```
assertion:
  name: <schema_validate | file_nonempty_parse | exit_code_zero | self_consistency>
  result: <pass | fail>
  evaluated_at: <timestamp>
  detail: <failure reason, empty when result == pass>
```

A task with a missing, `null`, or un-evaluated `assertion` block is not `success`; it is `unverified`.

## 3. Duration flagging

- Compute the median duration per output type from the completed-task history for that type.
- If a task's duration exceeds **2x the type median**, it is flagged `slow_success` instead of plain `success`.
- `slow_success` still counts as success for completion accounting, but is excluded from fast-path latency statistics.

## 4. Retry flagging

- If `retry_count > 0`, the task is flagged `degraded_success` regardless of duration.
- If both conditions hold (duration > 2x type median **and** `retry_count > 0`), the flag is `degraded_success` and the record additionally carries `slow: true`.

## 5. Flag precedence

`unverified` > `degraded_success` > `slow_success` > `success`.

A task is reported under the highest-precedence flag that applies.