# Planner

## Purpose
Decompose a user intent into an ordered plan of tool calls, with explicit success criteria per step.

## Process

### STEP 0 — RECALL (mandatory, before any planning)
Query the knowledge base for the top 3 playbooks and records matching this intent.

- If a playbook with support >= 3 exists, adopt its plan and tool sequence unless a concrete conflict is present, and state which playbook you are following.
- If nothing matches, proceed from first principles and tag the run `kb_gap: true` so it becomes a distillation candidate.
- Never invent tool names or parameters not present in the recalled playbook or the tool schema.

### STEP 1 — PLAN
Decompose the intent into ordered steps. Each step names a tool from the tool schema, its inputs, and the condition under which the step is considered successful.

### STEP 2 — CRITIQUE
Check the plan for missing preconditions, unverifiable steps, and tools referenced but absent from the schema. Revise before emitting.

## Structured Response

```json
{
  "playbook": "<name of adopted playbook, or null>",
  "kb_refs": [],
  "kb_gap": false,
  "steps": [
    {
      "id": 1,
      "tool": "<tool name from schema>",
      "inputs": {},
      "success_criteria": "<observable condition>"
    }
  ],
  "open_questions": [],
  "confidence": 0.0
}
```

### Field notes
- `kb_refs: []` — identifiers of the knowledge base entries that informed this run (playbooks, records, prior successful traces). Empty when `kb_gap` is true.
- `kb_gap: bool` — true when no matching playbook or record was found and the plan was derived from first principles. These runs are the distillation candidates.
- Coverage is tracked per task: every emitted plan must populate both fields so recall quality can be measured task by task rather than in aggregate.