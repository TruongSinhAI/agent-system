```markdown
# Task Instructions

## 0. Retrieval Preamble (run before any other step)

1. Run the knowledge base search for the current task:

   ```
   kb search "<task_type> <input summary>" --top-k 5
   ```

   Substitute `<task_type>` with the task's type and `<input summary>` with a short
   one-line summary of the current input.

2. Render the returned entries verbatim as a `## Prior Knowledge` block placed
   immediately above your working notes. Each entry must show its `id`, `content`,
   `confidence`, and `hit_count`:

   ```markdown
   ## Prior Knowledge
   - **<id>** (confidence: <confidence>, hit_count: <hit_count>)
     <content>
   - **<id>** (confidence: <confidence>, hit_count: <hit_count>)
     <content>
   ```

   If the search returns nothing, render `## Prior Knowledge` with the single line
   `(no entries matched)`.

### Rules for using prior knowledge

1. **Match found (confidence >= 0.7):** if a prior pattern matches the current
   situation with `confidence >= 0.7`, follow that pattern. Note the provenance in
   the result record as `kb_refs: [ids]`, listing the ids of every entry you relied on.
2. **Conflict with observation:** if the prior knowledge conflicts with what you
   currently observe, say so explicitly — state the conflicting entry id, what it
   claims, and what the observation shows — and **prefer the observation**. Do not
   silently resolve the conflict.
3. **No match:** if no entry matched, emit `kb_miss: true` in the result record.

## 1. Execute the Task

<existing task instructions continue here>

## 2. Closing Step

Record one reusable lesson from this task as a candidate KB entry: the situation,
the action taken, the outcome, and the condition under which the lesson applies.
Submit it as a candidate (not yet authoritative) so it can be reviewed and promoted
into the knowledge base.

### Mandatory structured self-report

Before finishing, emit a JSON block with the following fields:

- `confidence` — your confidence in the completed result, as a number from 0 to 1.
- `steps_taken` — the count of steps you performed to complete the task.
- `tools_used` — a list of the tools you invoked.
- `ambiguity_encountered` — a boolean plus text: `true`/`false` and a short
  description of the ambiguity (or `null`/empty text if none was encountered).
- `reusable_pattern` — one sentence describing the reusable pattern applied, or
  `null` if none applies.

```json
{
  "confidence": 0.0,
  "steps_taken": 0,
  "tools_used": [],
  "ambiguity_encountered": { "value": false, "text": null },
  "reusable_pattern": null
}
```

The completion handler parses this block and stores it alongside the task record.
Every `reusable_pattern` value is fed into the knowledge base ingestion job.
```