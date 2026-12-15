# Router Specification

## 1. Mandatory Knowledge-Lookup Rule

Before executing **any** task, the router **must** query the knowledge base (KB) for entries matching the task's trigger signature.

### 1.1 Lookup Procedure

1. Compute the task's **trigger signature** from the incoming task payload.
2. Query the KB for all entries whose trigger signature matches (exact or fuzzy above threshold).
3. Evaluate each candidate match on:
   - `confidence` — similarity between the stored trigger signature and the current task signature.
   - `hit_count` — number of prior successful executions of that stored pattern.

### 1.2 Match Conditions

A match is considered **authoritative** when **both** conditions hold:

| Condition | Threshold |
|---|---|
| `confidence` | `>= 0.7` |
| `hit_count` | `>= 3` |

### 1.3 Routing Outcomes

- **Authoritative match found** → the task is executed **using the stored pattern** (no re-planning), and the task is tagged:
  - `kb_guided=true`
- **No authoritative match exists** → the task proceeds **normally** through the standard execution path, and the task is tagged:
  - `kb_candidate=true`

Both tags are mutually exclusive; every task must carry exactly one of them.

## 2. Success Metric

The success metric is updated to report the following as **separate counters**:

- `kb_guided_success_rate` — the proportion of `kb_guided=true` tasks that completed successfully.
- `kb_candidate_count` — the number of `kb_candidate=true` tasks encountered (i.e., tasks that had no authoritative KB match).

Reporting these as distinct counters makes **knowledge coverage an explicit, tracked number** rather than an implicit property of overall success.

### 2.1 Coverage Trend

Knowledge coverage is derived from the two counters and is expected to trend toward **100%**:

```
coverage = kb_guided_count / (kb_guided_count + kb_candidate_count)
```

A rising `coverage` (and a falling `kb_candidate_count` relative to total task volume) indicates the KB is absorbing more of the recurring task population. Each `kb_candidate=true` task is a coverage gap and a candidate for new pattern capture.