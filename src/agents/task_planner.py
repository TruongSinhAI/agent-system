## Prior precedent

> **Injection point — retrieve before planning begins:** embed the incoming task intent, retrieve the top-3 **approved** knowledge entries by cosine similarity, and substitute the returned records below before planning starts. Each record must be rendered with its **steps**, **tools**, and **parameters** exactly as stored, plus its `entry_id` and `similarity` score.
>
> **Context cap:** total injected precedent must not exceed **800 tokens**. If the top-3 exceed the cap, drop the lowest-similarity record(s) entirely — never truncate mid-field — and record the drop in the ledger.

```
[RETRIEVED: 1] entry_id=<id> | similarity=<score>
  Steps:      <ordered step list>
  Tools:      <tool sequence>
  Parameters: <key=value set>

[RETRIEVED: 2] entry_id=<id> | similarity=<score>
  Steps:      <ordered step list>
  Tools:      <tool sequence>
  Parameters: <key=value set>

[RETRIEVED: 3] entry_id=<id> | similarity=<score>
  Steps:      <ordered step list>
  Tools:      <tool sequence>
  Parameters: <key=value set>
```

### How to use the retrieved precedent

1. **Similarity >= 0.90 → reuse.** If a retrieved entry has similarity >= 0.90, reuse its tool sequence (order, tools, and parameter shape) unless the current task differs materially. "Differs materially" means: different task type, different target system or artifact, different success criteria, or a required tool that is absent from the entry.
2. **Similarity < 0.90 → reference only.** Treat any entry below 0.90 as background reference. Do **not** copy its tool sequence wholesale; select individual steps only where they clearly apply, and re-derive the rest from the current task.
3. **Relevance filter.** Do not cite precedent that does not address the current task type. If a retrieved record targets a different task type, omit it from the plan, from any rationale, and from the `<novelty>` declaration — even if its similarity score is high.
4. **No applicable entry.** If retrieval returns nothing, or every returned record is filtered out by rule 3 (or dropped by the 800-token cap), you must state it explicitly rather than leaving the section blank or silently proceeding:

```
No prior precedent applies to this task.
```

### Ledger logging

Every execution writes a ledger record containing the retrieval outcome:

- `injected_entry_ids`: the ordered list of `entry_id`s actually injected under `## Prior precedent` (empty list if none were injected).
- `retrieved_entry_ids`: the raw top-3 returned before relevance filtering and the cap.
- `tokens_injected`: token count of the injected precedent block.
- `dropped_by_cap`: entry IDs removed to satisfy the 800-token cap, if any.
- `no_precedent_emitted`: `true` if the explicit no-precedent statement was emitted.

### After completion — novelty declaration

Emit a `<novelty>` tag declaring whether this execution deviated from the closest retrieved entry (the highest-similarity record that is relevant to the current task type):

```
<novelty>
  closest_entry: <entry_id or "none">
  similarity: <score or "n/a">
  deviated: <true|false>
  deviation_summary: <what differed and why, or "n/a">
</novelty>
```

If `deviated: true`, append the deviation to the pending ingestion queue so it can be considered for promotion into a new or updated knowledge entry. The queue entry must include: the task intent, the closest entry id, the deviation summary, the tool sequence actually executed, and the parameters used.