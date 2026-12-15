# Golden Regression Fixtures

Turn the most common successful production tasks into replayable golden fixtures so that any change to the agent prompt, model, tool implementations, or orchestration order is caught in CI before it reaches users.

---

## 1. Fixture generator

New module: `tools/regression/generate_fixtures.py`

Selects the **N highest-frequency successful tasks** from the task log, snapshots each one, and writes a fixture per task to `tests/regression/cases/*.json`.

### Selection rules

A task is eligible only if:

- it terminated in a **successful** state (`status == "success"`, no human override, no retry-after-failure);
- its output validated against the current declared output schema at the time of execution;
- it is not filtered out by `--exclude` / redaction rules (PII, secrets, tenant-specific data);
- its tool-call trace is complete (no truncated or missing spans).

Eligible tasks are grouped by **task signature** (`agent + normalized tool sequence + input shape hash`), the groups are ranked by occurrence count, and the top `N` are exported. Default `N = 25`, overridable with `--top`.

### CLI

```bash
# Export the 25 most frequent successful tasks (normal CI/pre-commit use)
python -m tools.regression.generate_fixtures --top 25

# Deliberately re-baseline fixtures after an intentional change
python -m tools.regression.generate_fixtures --top 25 --refresh \
    --reason "v2 tool adapter: http.get now returns flattened headers"

# Preview without writing
python -m tools.regression.generate_fixtures --top 25 --dry-run
```

| Flag | Meaning |
|---|---|
| `--top N` | Number of highest-frequency successful tasks to export (default `25`) |
| `--refresh` | Overwrite existing fixtures **and** reset their baseline metadata. Requires `--reason`. |
| `--reason TEXT` | Mandatory justification recorded in each refreshed fixture's `baseline` block |
| `--dry-run` | Print the selection and diff summary; write nothing |
| `--include GLOB` / `--exclude GLOB` | Filter by task signature |
| `--out DIR` | Output directory (default `tests/regression/cases`) |

Without `--refresh`, the generator is **additive**: it writes new cases and never silently mutates an existing baseline, so an unintentional agent/tool change cannot launder itself into the golden set.

### Determinism & hygiene

- Inputs are canonicalized (sorted keys, normalized timestamps → `{{NOW}}`, normalized IDs → `{{ID:*}}`) before hashing and snapshotting.
- Secrets and PII are replaced by typed placeholders (`{{SECRET:aws_key}}`) and the redaction map is stored alongside, so replay can rehydrate consistently.
- Fixture files are written sorted and stable-formatted so `git diff` on `tests/regression/cases/` is reviewable.

---

## 2. Fixture format

`tests/regression/cases/<case_id>.json`

```json
{
  "schema_version": "1.0",
  "case_id": "invoice.reconcile#3",
  "task_signature": "invoice.reconcile",
  "input": {
    "payload": { "invoice_id": "{{ID:invoice}}", "period": "2025-04" },
    "context": { "locale": "en-US" }
  },
  "expected_output": {
    "schema": "schemas/invoice_reconcile_output.v3.json",
    "value": { "status": "reconciled", "delta_cents": 4200 }
  },
  "expected_tool_calls": [
    { "seq": 1, "name": "ledger.fetch", "version": "2.4.1", "args": { "invoice_id": "{{ID:invoice}}" }, "result_sha": "9f2c…" },
    { "seq": 2, "name": "http.get",     "version": "1.9.0", "args": { "url": "https://api.example/tax" }, "result_sha": "1ab7…" },
    { "seq": 3, "name": "ledger.post",  "version": "2.4.1", "args": { "entry": "…" }, "result_sha": "77de…" }
  ],
  "tolerances": {
    "extra_tool_calls_allowed": 0,
    "reorder_allowed": false,
    "numeric_epsilon": 0.0
  },
  "baseline": {
    "refreshed_at": "2025-05-02T10:14:03Z",
    "refreshed_by": "ada@example.com",
    "reason": "initial capture from prod-logs/2025-W18",
    "agent_version": "2