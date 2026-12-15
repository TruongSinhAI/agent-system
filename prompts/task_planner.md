## Relevant Prior Art

**Mandatory.** Before drafting any plan, the planner must ground itself in existing organizational knowledge.

### Retrieval step

Execute exactly one retrieval call against the knowledge base:

```python
entries = kb.search(query=task_description, k=5)
```

- `query` must be the raw `task_description` string, unmodified.
- `k` must be `5`. Do not retrieve fewer entries; if fewer than 5 exist, note the shortfall explicitly in the plan header.
- Retrieval failure or an empty result set is a blocking error: surface it and halt planning rather than proceeding ungrounded.

### Inline presentation

Inline all retrieved entries verbatim into the `## Relevant Prior Art` block of the plan, one per line, in the following format:

```
- [rule] <rule text> (used in N similar tasks, success rate X%)
```

Where:
- `<rule text>` is the entry body, quoted as stored — do not paraphrase, summarize, or merge entries.
- `N` is the entry's recorded usage count across similar tasks.
- `X%` is the entry's recorded success rate, to one decimal place.

Preserve retrieval rank order (rank 1 first). Do not re-sort by confidence, recency, or success rate.

### Disposition per rule

For **every** retrieved rule, the plan must state an explicit disposition — one of exactly three values:

- **FOLLOW** — the rule applies as written; cite the specific plan step(s) that implement it.
- **ADAPT** — the rule applies in modified form; state the original rule, the adaptation, and the reason the deviation is justified by this task's constraints.
- **DEVIATE** — the rule does not apply; state the concrete reason (scope mismatch, conflicting prior rule, obsolete entry, task-specific exception).

Silence is not a valid disposition. An entry with no stated disposition makes the plan invalid and must be rejected before execution begins.

### Candidate entries from execution

The planner must reserve a `## Candidate Knowledge Entries` section in the plan, and must instruct the executor to log there any insight discovered during execution that is not already covered by a retrieved rule. Each candidate entry must record:

1. The proposed rule statement.
2. The task/step in which it was discovered.
3. The evidence observed (what was tried, what happened).
4. Whether it contradicts, refines, or is orthogonal to any retrieved rule (name the rule if so).

Candidate entries are proposals only. They are queued for human review and must not be written back to the knowledge base automatically.