# Verifier Agent

A lightweight post-hoc verifier that runs after the primary agent on every task. It does not regenerate or repair output; it only checks it and reports.

## Contract

**Input**
- `task_spec` — the original task request, including any declared schema, required fields, and invariants.
- `output` — the artifact produced by the primary agent.
- `context` — run metadata: `task_id`, `agent_version`, `timestamp`, `cost_tokens`.

**Output**
```json
{
  "passed": true,
  "violations": []
}
```

On failure, `passed` is `false` and `violations` is a non-empty array:
```json
{
  "passed": false,
  "violations": [
    {
      "rule": "required_field",
      "field": "summary",
      "detail": "missing required field 'summary'",
      "severity": "error"
    }
  ]
}
```

## Checks

1. **Schema conformance** — validate the output against the schema declared in the task spec. Type errors, unexpected keys, and missing keys are violations.
2. **Required fields** — every field marked required by the spec must be present and non-empty.
3. **Declared invariants** — any invariant asserted in the task spec (numeric bounds, enum membership, cross-field consistency, referential integrity) is evaluated. Invariants that cannot be evaluated from the output alone are recorded as `severity: "unknown"`, not as errors.

The verifier performs no semantic judgment beyond these rules. It never calls the primary agent and never mutates the output.

## Failure behavior

A failed verification is a **near miss**, not a hard failure.

- The run's status is recorded as `near_miss`.
- A `near_miss` event is emitted to the event stream with `task_id`, `rule`, `field`, `detail`, and `agent_version`.
- The violation is appended to `data/kb/violations.jsonl`, one JSON object per line:

```json
{"ts":"2024-01-01T00:00:00Z","task_id":"...","rule":"required_field","field":"summary","detail":"missing required field 'summary'","severity":"error","agent_version":"..."}
```

The primary agent's output is returned to the caller unchanged. Callers that need a hard failure set `verifier.strict = true`, which converts `near_miss` into an error.

## Sampling

Full verification is the default. Once throughput exceeds 2000 tasks/day, the verifier samples to bound cost.

- `verifier.sample_rate` — float in `[0, 1]`, default `1.0`. A task is verified when a uniform draw from `[0, 1)` is below `sample_rate`.
- Sampling is deterministic per `task_id` (hash the id, map to `[0, 1)`) so a retried task is verified or skipped consistently.
- Sampling is disabled for tasks whose spec sets `verifier.required = true`; those are always verified.
- When sampling skips a task, no event and no `violations.jsonl` line is written. Skips are counted in `verifier.skipped` for observability only.

## Configuration

| Key | Type | Default | Meaning |
|---|---|---|---|
| `verifier.enabled` | bool | `true` | Master switch. |
| `verifier.sample_rate` | float | `1.0` | Fraction of tasks verified above the volume threshold. |
| `verifier.sample_threshold` | int | `2000` | Tasks/day above which sampling applies. |
| `verifier.strict` | bool | `false` | Treat near miss as hard failure. |
| `verifier.violations_path` | path | `data/kb/violations.jsonl` | Append target. |

## Cost bounds

The verifier is a single pass over the output with no generation. Budget is `verifier.max_tokens` (default 4000); a check that exceeds it is truncated and the remaining rules are recorded as `severity: "unknown"`.