```markdown
# Knowledge Base Promotion Policy

## 1. Purpose

Allow high-confidence, repeatedly-validated knowledge entries to graduate from
passive knowledge-base records into first-class, executable rule files under
`rules/`, while keeping full provenance so that any promoted rule can be traced
back to its origin and demoted if it stops earning its place.

## 2. Promotion criteria

A knowledge entry is eligible for auto-promotion only when **all** of the
following hold simultaneously:

| Criterion | Requirement |
|---|---|
| `hit_count` | `>= 5` |
| `confidence` | `>= 0.9` |
| `recovered` outcomes | `== 0` across the entry's entire lifetime (no manual recovery, no override, no repair) |

All three conditions are evaluated against lifetime counters, not windowed or
rolling counters. A single `recovered` outcome permanently disqualifies the
entry until that counter is explicitly reset by an operator.

## 3. Promotion action

When an entry satisfies the criteria, the system auto-generates a rule file:

- **Location:** `rules/`
- **Filename:** derived from the entry's signature (the canonical signature
  string used by the knowledge base), normalized to a filesystem-safe slug.
- **Body contents:**
  1. The entry's step sequence, rendered as an **ordered checklist**
     (one checkbox per step, in execution order).
  2. A **one-line precondition** stating when the rule applies.

## 4. Required provenance fields

Every auto-promoted rule file MUST carry:

- `source_kb_id` — the identifier of the originating knowledge-base entry.
- `promoted_at` — the timestamp at which promotion occurred.

These fields make provenance traceable from rule back to source entry.

## 5. Cap

Auto-promoted rules are capped at **20**. Once 20 auto-promoted rules exist,
further eligible entries are queued rather than promoted, and promotion resumes
as slots free up.

## 6. Demotion

A promoted rule is demotable when its source entry's `hit_count` stalls — i.e.
the entry stops accumulating hits. Demotion reverses the promotion: the rule is
retired from `rules/`, freeing a slot under the cap of 20, and the entry
returns to normal knowledge-base treatment.

## 7. Rule file template

```
source_kb_id: <kb-entry-id>
promoted_at: <ISO-8601 timestamp>

# <rule title>

Precondition: <one-line precondition>

## Steps

- [ ] <step 1>
- [ ] <step 2>
- [ ] <step 3>
```
```