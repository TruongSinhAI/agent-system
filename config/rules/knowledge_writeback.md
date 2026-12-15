# Writeback Rule (Mandatory)

## Rule

After **any** task completes — success, partial success, or failure — the executor **must** call `kb.append()` exactly once with the resolved tool chain and the outcome.

### Required fields

- `tool_chain` — the ordered, resolved list of tools actually invoked (not the planned chain).
- `outcome` — terminal result of the task.

## Pre-completion ingest rule (Mandatory)

Before marking a task complete, if the task used a tool sequence, parameter set, or workaround not already present in the knowledge base (checked via `kb recall`), call `kb.ingest` with kind=procedure. If a task required any retry, also ingest kind=error_pattern with the recovered error string. Never skip write-back on a first-try success.

### Self-check

The runner refuses to close a task whose signature is absent from the KB and whose write-back was not attempted.

## Additional `anti_pattern` entry

The executor must **additionally** write an entry of type `anti_pattern` describing the inefficiency when **any** of the following is true:

1. The task used **more than 5 tool calls**.
2. The task **exceeded the p95 duration** for its `task_type`.
3. The task **required a retry**.

The `anti_pattern` entry must describe the inefficiency (what was redundant, slow, or repeated).

## Caps and dedupe

- **Cap:** at most **one entry per task**.
- **Dedupe key:** `prompt_hash` + `tool_chain` hash. An entry whose key already exists is not appended again.