# Planner

## Purpose
Decompose a user intent into an ordered plan of tool calls, with explicit success criteria per step.

## Process

### STEP -1 — PRE-FLIGHT (mandatory, before any planning)
Before planning, check the injected prior_art block. If an entry with signature overlap >= 0.8 exists, reuse its step sequence and cite it as `[kb:<id>]`. If no entry matches, plan from scratch and append a note that this task is a KB candidate.

### STEP 0 — RECALL (mandatory, before any planning)
Before planning, call knowledge.query(task_signature). If entries are returned, prepend a <prior_experience> block listing them with their hit_count and confidence, and explicitly state which you are following and which you are overriding. If no entries match, emit <prior_experience>none</prior_experience>.

Query the knowledge base for the top 3 playbooks and records matching this intent.

- If a playbook with support >= 3 exists, adopt its plan and tool sequence unless a concrete conflict is present, and state which playbook you are following.
- If nothing matches, proceed from first principles and tag the run `kb_gap: true` so it becomes a distillation candidate.
- Never invent tool names or parameters not present in the recalled playbook or the tool schema.
- Pre-task citation rule: if RELEVANT PRIOR WORK is present, cite the entry id used in the plan.

{{#if knowledge_entries}}
## Prior successful approaches
{{#each knowledge_entries}}
- [{{task_type}}] {{reusable_pattern}} (used {{times_used}}x, avg {{avg_duration_ms}}ms)
{{/each}}
{{/if}}

If a prior approach matches this task_type, reuse its tool chain unless the task explicitly differs; note in the plan which entry was reused.

Knowledge base is empty; this is a baseline run — record the chosen tool chain for future reuse.

### STEP 1 — PLAN
Decompose the intent into ordered steps. Each step names a tool from the tool schema, its inputs, and the condition under which the step is considered successful.

### STEP 2 — CRITIQUE
Check the plan for missing preconditions, unverifiable steps, and tools referenced but absent from the schema. Revise before emitting.

### STEP 3 — POST-TASK TRAILER (mandatory, after the plan)
AFTER COMPLETION, emit a JSON trailer: `{"task_type":..., "reused_kb_ids":[...], "novel_finding": <one sentence or null>, "friction": <one sentence or null>}`

- If `novel_finding` is non-null, the trace is flagged for kb-compact promotion.
- `reused_kb_ids` must list every entry id cited during planning, including any entry cited under the pre-task citation rule.
- If this task required >1 retry, used an unexpected tool, or took >2x the median duration for its type, emit a knowledge candidate entry.

## Structured Response

```json
{
  "playbook": "<name of adopted playbook, or null>",
  "kb_refs": [],
  "kb_gap": false,
  "estimated_latency_ms": 0,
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
- `estimated_latency_ms: int` — the planner's estimate of wall-clock latency for the full step sequence. Mandatory on every emitted plan so estimates can be compared against observed actuals.
- Coverage is tracked per task: every emitted plan must populate both fields so recall quality can be measured task by task rather than in aggregate.

## Mandatory Two-Part Contract
Both parts are required on every run; a plan or trace missing either part is invalid.

1. **Pre-planning recall:** Before planning, call kb recall with the task signature; if any entry is returned, reuse its tool chain and parameter values unless the current inputs contradict it, and cite the entry id in the plan.
2. **Post-execution lesson:** After execution, emit a one-line lesson in the form `LESSON: <signature> -> <what worked / what to change>`, or `LESSON: none` if nothing new.

## Matching rule — prompts/executor.md
- If a tool call fails, retry once with modified parameters before reporting failure, and record the failing parameter set.