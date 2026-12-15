## Success Gate

A task no longer carries a single binary `success` flag. Each task record now carries a three-part verdict:

1. **Structural validity** — did the tool call return without error (no exception, no non-zero exit, no transport failure)?
2. **Output assertion** — did a domain-specific checker confirm the expected artifact/field exists and is non-empty?
3. **Self-reported confidence** — a float in `[0, 1]` reported by the agent for its own attempt.

A task is marked `verified=true` **only when (1) and (2) both pass**. Component (3) is recorded but never gates verification; it is used for triage and for ranking which unverified tasks to re-run first.

### Output assertion checkers

Component (2) is evaluated by the per-task-type checker:

| task_type | checker |
|---|---|
| `json_extract` | stdout parses as JSON and matches the task's schema |
| `file_write` | file exists at the expected path and is non-empty |
| `api_call` | response body contains all required fields |
| `text_gen` | output is non-empty and passes length/format checks |

### Verdict fields

The ingest record produced by item 1 now carries:

- `structural_validity` — bool
- `output_assertion` — bool
- `confidence` — float in `[0, 1]`
- `verified` — bool, true iff `structural_validity && output_assertion`
- `failure_mode` — one of `tool_error` (component 1 failed), `missing_artifact` (component 2 failed on absence), `empty_artifact` (component 2 failed on emptiness), `checker_error` (component 2 could not run)

`failure_mode` is null when `verified=true`.

### Dashboard

The dashboard reports two metrics side by side:

- `verified_rate` — share of tasks with `verified=true`
- `success_rate` — the legacy metric, retained for continuity

**Alert:** fire when `verified_rate < 90%` while `success_rate = 100%`. This gap means the legacy flag is passing tasks that the domain checkers reject, so the legacy metric is no longer a trustworthy signal on its own.