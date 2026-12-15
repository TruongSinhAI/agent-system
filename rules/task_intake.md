# Task Intake Contract

## Rule INTAKE-001 — Machine-Checkable Acceptance Criteria Are Mandatory

Every task entering the execution queue **must** declare, before any executor is dispatched:

1. `acceptance_criteria` — **2 to 5** machine-checkable assertions. Each assertion must be independently evaluable by the verifier without human interpretation (e.g. an exit code, a schema validation, a regex, a file-existence check, a numeric threshold, a diff assertion).
2. `expected_output_schema` — a JSON Schema (or equivalent structural contract) describing the shape of the task's output artifact.

Tasks that arrive without these fields are **not rejected**. They are routed through automatic enrichment instead.

---

## Intake Pipeline

```
task submission
      │
      ▼
┌──────────────────┐
│ IntakeValidator  │── criteria present & well-formed ──► criteria_source: explicit
└──────────────────┘
      │ absent / malformed
      ▼
┌──────────────────────────────────────────────────────────┐
│ IntakeNormalizer                                         │
│  inputs:  task title, task prompt,                       │
│           5 nearest knowledge-base entries (top-k = 5,   │
│           cosine similarity over the task embedding)     │
│  output:  candidate acceptance_criteria[] +              │
│           candidate expected_output_schema +             │
│           confidence score in [0.0, 1.0]                 │
└──────────────────────────────────────────────────────────┘
      │
      ├── confidence > 0.85 ──► applied directly ──► criteria_source: inferred
      │
      └── confidence <= 0.85 ──► surfaced for one-click human
                                 confirmation ──► criteria_source: inferred
                                 (confirmation skipped/declined ──► none)
```

### IntakeNormalizer

- Retrieves the **5 nearest knowledge-base entries** relative to the task title/prompt and uses them, together with the title and prompt, to synthesize candidate `acceptance_criteria` and `expected_output_schema`.
- Emits a calibrated `confidence` score alongside each candidate set.
- **Auto-apply path (confidence > 0.85):** candidate criteria are written straight onto the task record; no human interaction is required.
- **Confirmation path (confidence ≤ 0.85):** candidate criteria are surfaced to the operator as a single reviewable proposal that can be accepted, edited, or discarded with **one click**. The task remains in `intake_pending` state until resolved.

### Guarantees enforced at intake

- After enrichment, the task must hold between **2 and 5** assertions; sets outside that range are rejected back to `IntakeNormalizer` for resynthesis (max 2 attempts), then fail intake.
- No assertion may be free-text prose; each must carry a `check` descriptor the verifier can execute.
- `expected_output_schema` must validate against a trivial empty-object probe.

---

## Task Record Storage

Enriched (or supplied) criteria are persisted **on the task record itself**, not in a side table, so they travel with the task through every downstream stage:

```json
{
  "task_id": "...",
  "title": "...",
  "prompt": "...",
  "acceptance_criteria": [
    {
      "id": "ac-1",
      "statement": "output file ./dist/report.json exists and is valid JSON",
      "check": { "type": "json_schema_file", "path": "./dist/report.json", "schema_ref": "..." }
    }
  ],
  "expected_output_schema": { "type": "object", "required": ["..."], "properties": { } },
  "intake": {
    "intake_enriched": true,
    "criteria_source": "inferred",
    "normalizer_confidence": 0.91,
    "kb_entries_used": ["kb:1234", "kb:2210", "kb:0098", "kb:4471", "kb:3355"],
    "human_confirmed": false,
    "enriched_at": "2024-01-01T00:00:00Z"
  }
}
```

`src/verification/verifier.py` reads `task["acceptance_criteria"]` and `task["expected_output_schema"]` directly from the record it is handed and evaluates each assertion, emitting a per-assertion pass/fail result. The verifier performs no inference of its own — if the fields are missing, it fails the task with `VERIFIER_NO_CRITERIA` rather than guessing.

---

## Required Logging

Every task emits, at intake completion and again at terminal state:

| Field | Type | Values |
| --- | --- | --- |
| `intake_enriched` | bool | `true` if `IntakeNormalizer` ran and produced criteria; `false` if criteria were supplied explicitly |
| `criteria_source` | enum | `explicit` — declared by the submitter · `inferred` — synthesized by `IntakeNormalizer` (auto-applied or confirmed) · `none` — no criteria available; task cannot be verified |

Example:

```json
{
  "event": "task_intake_complete",
  "task_id": "...",
  "intake_enriched": true,
  "criteria_source": "inferred",
  "criteria_count": 3,
  "normalizer_confidence": 0.91,
  "human_confirmed": true
}
```

`criteria_source: none` is always logged at `warning` level and blocks dispatch to any verifier-backed executor.