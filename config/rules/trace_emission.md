# Trace Emission Rule (Mandatory)

Every task MUST emit exactly one trace record before it is considered complete. A task that fails to emit a trace record is marked **incomplete for telemetry purposes**, even if the user-facing result succeeded and was delivered.

## Required fields

Each trace record MUST contain:

- `task_signature` — stable identifier of the task (e.g. `repo.fix.lint.2024-05-11`)
- `task_type` — one of `code_edit`, `search`, `build`, `test`, `review`, `document`, `other`
- `tools_invoked` — ordered list of tool names, in the order they were called
- `prompt_variant` — the id of the prompt variant used
- `duration_ms` — wall-clock duration in milliseconds
- `token_cost` — total tokens consumed (input + output)
- `retry_count` — number of retries attempted
- `outcome_summary` — a single line describing the result

## Inline schema (self-enforcing)

```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "TaskTrace",
  "type": "object",
  "additionalProperties": false,
  "required": [
    "task_signature",
    "task_type",
    "tools_invoked",
    "prompt_variant",
    "duration_ms",
    "token_cost",
    "retry_count",
    "outcome_summary"
  ],
  "properties": {
    "task_signature": { "type": "string", "minLength": 1 },
    "task_type": {
      "type": "string",
      "enum": ["code_edit", "search", "build", "test", "review", "document", "other"]
    },
    "tools_invoked": {
      "type": "array",
      "items": { "type": "string", "minLength": 1 }
    },
    "prompt_variant": { "type": "string", "minLength": 1 },
    "duration_ms": { "type": "integer", "minimum": 0 },
    "token_cost": { "type": "integer", "minimum": 0 },
    "retry_count": { "type": "integer", "minimum": 0 },
    "outcome_summary": { "type": "string", "minLength": 1, "maxLength": 280 }
  }
}
```

## Enforcement

1. Emit the trace record as the final action of the task, before reporting completion.
2. Validate the record against the schema above; a record that fails validation is not emitted.
3. If emission fails or the record is invalid, the task is recorded as `incomplete_telemetry` regardless of user-facing success.
4. Never omit a field to shorten the record; use `[]` for `tools_invoked`, `0` for `duration_ms`, `token_cost`, and `retry_count` when genuinely zero.