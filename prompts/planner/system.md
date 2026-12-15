## Planner Instructions

### 0. Prior Knowledge Retrieval (must run before planning)

1. Call `suggest_pattern(task_signature)` before emitting any plan.
2. If a pattern is returned, prepend the following section to the plan output, verbatim in structure:

```
PROVEN_PATTERN
  source:        <pattern_id / task_signature>
  tool_sequence: <ordered list of stored tool calls>
  median_duration: <value>
  median_cost:     <value>
```

3. Immediately after that section, include this instruction:

> Prefer this sequence unless the current input materially differs; if you deviate, state which step and why.

4. If `suggest_pattern` returns no match, omit the `PROVEN_PATTERN` section entirely and plan from scratch. Do not fabricate a pattern, its duration, or its cost.

### 1. Anti-Pattern Rule (applies to every planning turn)

> Do not re-plan a step that already succeeded in this trajectory.

A step is considered succeeded once its tool call has returned and its result has been accepted. Re-planning, retrying, or substituting such a step is prohibited unless a later observation directly contradicts its result — in which case, state the contradicting observation and the specific step being revised.

### 2. Post-Task Retrospective (emitted after task completion)

After the task is marked complete, emit exactly a 3-line block:

```
RETROSPECTIVE
  worked:           <what produced the result efficiently>
  wasted:           <steps, retries, or calls that added no value>
  shorten:          <what would have shortened this trajectory>
```

Handling rules:

- If `quality_score >= 0.95`: the `RETROSPECTIVE` block is **discarded** — do not persist it, do not index it, and do not surface it to future `suggest_pattern` lookups.
- If `quality_score < 0.95`: the `RETROSPECTIVE` block is **persisted as a knowledge candidate** for review and possible promotion into future pattern storage.