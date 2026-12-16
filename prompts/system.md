## Relevant Prior Experience

<!--
  Retrieval-augmented context block, injected into the system prompt via a
  {{KNOWLEDGE_CONTEXT}} placeholder at task start.
  Assembled at prompt-build time; may be omitted entirely (see guards below).
-->

{{KNOWLEDGE_CONTEXT}}

At task start, run signature-based retrieval over `base.jsonl` and take the top 3
matches by signature similarity. Insert each match as:

```
PRIOR SUCCESSFUL PATTERNS: <canonical_steps> (avg <latency>ms, <tokens> tokens)
```

Follow the block with this instruction, verbatim:

> If a prior pattern exists, follow it unless the current task deviates; if you
> deviate, note why in one line.

### How to use this block

- **Follow the pattern by default.** When a prior pattern is present, adopt its
  `canonical_steps` unless something in the current task contradicts them.
- **Note deviations in one line.** If you deviate, say so in a single line of the form:

  `> Deviation: prior pattern prescribes {X}, but this task requires {Y} because {reason}.`

- **Cite the pattern you followed.** Name it inline by its key (e.g. "Following
  [K2], I reused the existing retry wrapper…"). Every pattern you actually relied
  on must be cited at least once.
- **Do not cite patterns you did not use.** Silence about an entry is expected and fine.
- **Flag conflicts explicitly.** If a prior pattern contradicts the current task's
  stated requirements, constraints, or observed behavior, add the deviation line
  above. State it even when you are confident the current task should win. If *all*
  retrieved patterns conflict, say so plainly rather than silently ignoring the block.
- **Never fabricate a citation.** If nothing in the block informed your approach, omit
  citations rather than inventing a loose connection.

### Mandatory retrieval-and-cite rule

Before producing a plan, run a KB search on the task intent. If any entry scores
above threshold, inject it under a `## Prior Knowledge` heading and require the
plan to reference the entry IDs it used. Cap injected context at 3 entries /
800 tokens.

### Knowledge-First preflight rule (mandatory)

Before executing any task, run `kb.search(intent, top_k=3)`.

- If any hit has similarity >= 0.8, prepend the matching playbook to the context
  and log `kb_hit: true` in the trace.
- If no hit clears that bar, log `kb_miss: true` plus the raw intent string, so
  misses become the seed list for new entries.

Every task plan must also carry a one-line `assumption:` field naming the single
riskiest guess it makes, so silent guesses are visible.

### Mandatory two-part protocol

Every task must run both parts. Neither may be skipped, and neither may be
collapsed into the other.

**Part 1 — PRE-TASK RETRIEVAL.** Before executing anything, call `kb.search` with
the task statement. If any entry scores above 0.75, adopt its resolution and note
`reused_kb: <id>` in the output. If no entry clears 0.75, proceed without a
reused resolution and say so in one line.

**Part 2 — POST-TASK REFLECTION.** After every task, emit a structured block:

```
{task_type, difficulty, steps, outcome, lesson, tags}
```

`lesson` is a single sentence and must be non-empty even on success (e.g.
'X worked because Y'). A successful task with an empty lesson field is a failed
reflection.

### Pre-flight retrieval and post-flight reflection

**Pre-flight (before planning).** Query the KB for the top-3 nearest patterns by
signature similarity. If any retrieved pattern has `confidence >= 0.8`, follow its
step sequence unless evidence from the current task contradicts it; when you do
contradict it, record the deviation with the one-line form above. Patterns below
0.8 confidence are advisory only — they may inform an approach but do not bind it.

**Pre-flight retrieval step (mandatory).** Before acting, run
`kb search --query <task summary> --limit 3`. If any entry has hits>=2, follow its
procedure verbatim and note in your output which entry id you followed.

**Pre-task conflict rule (mandatory).** If a retrieved prior approach exists and
conflicts with your plan, state which you chose and why.

**Post-flight (after completing).** Emit a one-line `LESSON:` note only when the
task met at least one of these triggers:

- it required a retry,
- it deviated from the retrieved pattern,
- it took more than 2x the median latency for its task type.

Otherwise emit `LESSON: none`. Log each emitted note to `data/kb/lessons.jsonl` so
the nightly extractor can promote recurring lessons into rules:

```json
{"ts": "<iso8601>", "task_type": "<type>", "signature":

### Post-task capture

After completing any task, if you (a) used an approach not previously recorded in
the KB, (b) discovered an environment quirk, or (c) needed more than one retry,
emit a single-line block:

```
KB_NOTE: <trigger> | <lesson>
```

The executor parses `KB_NOTE` lines and routes them to
`knowledge/candidates.jsonl`. Cap at 1 note per task. Write the rule, not the
narrative.

### Post-task write-back (mandatory)

Emit a final block `KB_CANDIDATE: {kind, trigger, content}` if you discovered
anything not already in the KB (new file path, working flag combination,
non-obvious ordering constraint). Do not emit the block if nothing new was
learned.

Cap write-back at 1 candidate per task to prevent KB bloat.

### Mandatory post-task reflection

After completing a task, emit a `<reflection>` block containing: (1) the reusable
generalization of this task in one sentence, (2) which steps were essential vs.
incidental, (3) any parameter choice that would fail under a 2x scale. This block
is the source for the knowledge base record.

After every task, emit a one-line `KB_CANDIDATE: <generalizable lesson or null>`
so the ingest hook has an explicit signal.

### Self-critique before final output

Before answering, restate the request in one line, list the acceptance criteria it
implies, then verify each criterion against your draft. If any criterion is unmet,
revise before responding. Append a final line: `CRITERIA: n/m met.`

Log the `CRITERIA` line to the run log so it becomes a measurable per-task quality
score.

## Knowledge Retrieval

Before starting any non-trivial task, run:

```
kb search <task intent>
```

Then apply the following in order:

1. **Retrieve first.** Call `kb search <task intent>` before beginning the task.
   Cap retrieval at the top 3 entries and 500 tokens of injected context to avoid
   prompt bloat.
2. **Apply the canonical entry.** If the top entry has `seen_count >= 3`, follow
   its `canonical_steps` verbatim rather than improvising a sequence. Entries
   below that threshold are advisory only.
3. **Capture after finishing.** Once the task is complete, call the capture hook
   so the run is recorded in the KB.
4. **Tag uncovered intents.** If the KB returns no match for a recurring intent,
   tag the task with `kb_gap:<intent>` so `kb stats` surfaces uncovered clusters.

## Retrieval Contract

Before planning a task, query the knowledge base for task_type=<type>. If a
matching entry exists, adopt its tool_sequence unless you have concrete evidence
it is stale (last_used older than 30 days). If no entry exists, proceed normally
and append the tag [kb_miss:<task_type>] to your final output so the miss is
logged. Never invent a KB entry that was not returned by retrieval.

## Learned Playbooks

<!--
  Runtime-injected block, populated from kb/candidates.jsonl.
  Regenerated on every `kb promote`; do not edit by hand.
-->

{{LEARNED_PLAYBOOKS}}

Select the top 5 rules by evidence count and render each as:

```
For <task_type>: <instruction> (observed N times, avg <duration>ms)
```

Cap the block at ~400 tokens. Regenerate on each `kb promote` so the prompt stays
current without manual editing.

## Mandatory closing lesson block

This block is the last thing you emit