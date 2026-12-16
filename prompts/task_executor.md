# Task Instructions

If RELEVANT PRECEDENTS are present below, follow the closest matching pattern unless it conflicts with the current task; note in the result block whether you deviated.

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

## 0.1 Retrieval Slot (required, injected before working notes)

Immediately after the `## Prior Knowledge` block, emit a `## Injected KB Records`
slot containing the **top-3** knowledge/entries records matched for the current
`task_signature`:

```
kb search --by task_signature "<task_signature>" --top-k 3
```

Render it verbatim in this exact shape (no paraphrase, no reordering):

```markdown
## Injected KB Records
1. **<id>** — score: <score> — <content>
2. **<id>** — score: <score> — <content>
3. **<id>** — score: <score> — <content>
```

Rules for this slot:

- The slot is **mandatory**: it must appear even when fewer than three records
  match, or when none match. In those cases emit the matching records you have and
  then the line `(no KB record matched)` for the missing positions.
- Never merge, summarize, or drop fields from an injected record; the executor's
  reasoning must be auditable against the raw record text.
- Any record you actually rely on must be listed in `kb_refs` in the result record.

## 0.2 Pre-Flight Block (mandatory, before any execution)

Before executing, query the knowledge base for task_signature matches. If a match
exists with hit_count >= 3, reuse its recorded tool sequence and skip exploratory
steps; note the reused entry ID in the result. If no match, execute normally and let
auto_capture record the trace.

## 0.4 Pre-Flight / Post-Flight Blocks (mandatory, executor prompt)

**PRE-FLIGHT** — Before planning, query knowledge/index.json for this task_signature;
if a playbook exists, start from its plan and only deviate with a stated reason.

**POST-FLIGHT** — Append a final line `LEARNING: <one sentence>` describing the single
reusable insight from this run, or `LEARNING: none` if the task was trivial/one-off.
Emit `CONFIDENCE: <0-100>` alongside LEARNING so the telemetry layer has a numeric
field to aggregate. The post-flight block is capped at 3 lines (LEARNING, CONFIDENCE,
and at most one deviation note) to avoid output bloat.

## 0.3 Two-Phase Memory Protocol (mandatory)

This protocol applies to every task, without exception. It has two phases: one
before acting and one after acting.

### Phase 1 — Before acting (retrieval)

Retrieve up to 3 knowledge entries matching this task's `task_type` and
`trigger_pattern`. If any retrieved entry has `hits >= 3`, follow its `steps` order
and reuse its `tools_used` list, unless you have concrete evidence that the entry is
stale. State which entry ids you are following before you begin execution.

### Phase 2 — After acting (capture)

Emit the post-task capture record. If you deviated from a retrieved entry's `steps`,
add a `deviation` field explaining why.

### Staleness rule

An entry older than 30 days with no hits in the last 14 days is treated as
**advisory only**, not authoritative: you may consult it for hints, but it does not
override your own observation or the current task input, and it does not by itself
justify skipping exploratory steps.

## 1. Execute the Task

<existing task instructions continue here>

## 2. Closing Step

Record one reusable lesson from this task as a candidate KB entry: the situation,
the action taken, the outcome, and the condition under which the lesson applies.
Submit it as a candidate (not yet authoritative) so it can be reviewed and promoted
into the knowledge base.

### Exit criterion

A task is only marked successful if its output passes the verification check;
otherwise mark as degraded and record the failure reason.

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

### Mandatory trailing block (graded confidence, assumptions, verification)

After the JSON block above, emit this trailing block. It is required on every task,
including failed and aborted ones:

```markdown
## Trailing Block
confidence: high|medium|low
assumptions:
- <assumption

## 3. Mandatory Closing Block (executor prompt)

Every task run must end with a closing block in exactly this shape. No field may be
omitted, merged, or reworded, and the block must appear even when the task failed or
was aborted.

```markdown
## Closing Block
confidence: low|medium|high
assumptions_made:
- <assumption 1>
- <assumption 2>
if_this_fails: <fallback action>
```

Field rules:

- `confidence` — one of the three literal grades `low`, `medium`, or `high`. Do not
  emit a number here; the numeric `CONFIDENCE` value belongs to the post-flight block
  only.
- `assumptions_made` — a non-empty list of every assumption you had to make in order
  to complete the task. If you genuinely made none, emit the single line
  `- none` rather than an empty list.
- `if_this_fails` — one concrete fallback action to take if the delivered output does
  not pass verification: name the action, not merely "retry".

### Routing rule for low confidence

Any task that self-reports `confidence: low` in this closing block is **not** counted
as a plain success. Route it to the review queue instead:

- Record the outcome as `queued_for_review` rather than `success`.
- Emit `review_queue: true` and a one-line `review_reason` in the structured
  self-report above.
