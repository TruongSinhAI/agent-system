## Prior Successful Executions

> **Injection point:** call `retriever.retrieve(task_intent, k=3)` and substitute the returned records below before planning begins. Each record must be rendered with its **steps**, **tools**, and **parameters** exactly as stored, plus its `playbook_id` and `similarity` score.

```
[RETRIEVED: 1] playbook_id=<id> | similarity=<score>
  Steps:      <ordered step list>
  Tools:      <tool sequence>
  Parameters: <key=value set>

[RETRIEVED: 2] playbook_id=<id> | similarity=<score>
  Steps:      <ordered step list>
  Tools:      <tool sequence>
  Parameters: <key=value set>

[RETRIEVED: 3] playbook_id=<id> | similarity=<score>
  Steps:      <ordered step list>
  Tools:      <tool sequence>
  Parameters: <key=value set>
```

### How to use the retrieved playbooks

1. **Similarity >= 0.90 → reuse.** If a retrieved playbook has similarity >= 0.90, reuse its tool sequence (order, tools, and parameter shape) unless the current task differs materially. "Differs materially" means: different task type, different target system or artifact, different success criteria, or a required tool that is absent from the playbook.
2. **Similarity < 0.90 → reference only.** Treat any playbook below 0.90 as background reference. Do **not** copy its tool sequence wholesale; select individual steps only where they clearly apply, and re-derive the rest from the current task.
3. **Relevance filter.** Do not cite prior executions that do not address the current task type. If a retrieved record targets a different task type, omit it from the plan, from any rationale, and from the `<novelty>` declaration — even if its similarity score is high.

### After completion — novelty declaration

Emit a `<novelty>` tag declaring whether this execution deviated from the closest retrieved playbook (the highest-similarity record that is relevant to the current task type):

```
<novelty>
  closest_playbook: <playbook_id or "none">
  similarity: <score or "n/a">
  deviated: <true|false>
  deviation_summary: <what differed and why, or "n/a">
</novelty>
```

If `deviated: true`, append the deviation to the pending ingestion queue so it can be considered for promotion into a new or updated playbook. The queue entry must include: the task intent, the closest playbook id, the deviation summary, the tool sequence actually executed, and the parameters used.