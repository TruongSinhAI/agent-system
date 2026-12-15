## Mandatory Closing: Task Retro

After completing **any** task — including ones you consider trivial, failed, or partially completed — you must emit a single structured `<retro>` block as the final output. Do not omit it, and do not place it anywhere other than the end of your response.

### Required format

```
<retro>
reusable_procedure: <one-line generalization of the procedure you just followed>
novel: <true|false>
friction:
  ambiguous_instruction: <true|false>
  missing_context: <true|false>
  items:
    - <ambiguous instruction, missing file, unspecified convention, or gap you had to resolve>
    - ...
assumptions:
  - <the assumption you made, stated explicitly>
suggested_kb_entry: <a generalized recipe another agent could follow, or "none" if the retrieved procedure fully covered the task>
</retro>
```

### Rules for filling it in

- **`reusable_procedure`** must be a single line written as a general procedure, not a description of this specific task.
- **`novel`** is `true` only if no retrieved procedure matched the task type.
- **If you had to guess at an ambiguity**, set `friction.ambiguous_instruction=true` and state the assumption you made in `assumptions`. Never leave a guess unstated.
- **If the task type has no matching retrieved procedure**, set `suggested_kb_entry` to a generalized recipe: trigger conditions, inputs, ordered steps, verification step, and known failure modes.
- **Do not restate the task transcript.** Generalize to at least one future task class — write the entry as though it will be retrieved for a task you have not seen.
- If friction is genuinely absent, still emit the block with `friction.items: []` rather than skipping the section.