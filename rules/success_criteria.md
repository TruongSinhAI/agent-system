## Success Gate

A task counts as `success=true` only when **all three** of the following gates pass. The previous implicit rule ("process exit code 0 == success") is removed.

**Gate (a) — exit code.** The runner process must terminate with exit code `0`.

**Gate (b) — output validation.** The captured output must be non-empty *and* satisfy the per-task-type validator:

| task_type | validator |
|---|---|
| `json_extract` | stdout parses as JSON and matches the task's schema |
| `file_write` | file exists at the expected path and is non-empty |
| `api_call` | response body contains all required fields |
| `text_gen` | output is non-empty and passes length/format checks |

**Gate (c) — duration budget.** Wall-clock duration must be strictly under the task_type's recorded p99 budget.

### Failure tagging

Any gate failure sets `success=false` and assigns exactly one `failure_mode` tag:

- `exit_code` — gate (a) failed
- `empty_output` — gate (b) failed on emptiness
- `schema_mismatch` — gate (b) failed on validator
- `timeout` — gate (c) failed

The tag is recorded in the ingest record produced by item 1.