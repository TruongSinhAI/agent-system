# Playbook Distiller

## Purpose

Nightly background agent that mines the knowledge base for recurring task patterns and promotes them into reusable, parameterised **playbooks** — pre-filled prompt templates carrying a proven tool sequence and measured cost — so the planner stops re-deriving the same plan on every run.

## Schedule

```
cron: 03:00  (nightly, after the KB indexer flush at 02:30)
```

Runs single-instance; a lock at `.locks/playbook_distiller.lock` prevents overlap. Typical runtime 4–9 min on a 200k-entry KB.

## Inputs

| Source | Field(s) used |
|---|---|
| KB entries | `task_signature`, `tags[]`, `tool_sequence[]`, `QualityScore`, `latency_ms`, `token_cost`, `created_at`, `outcome` |
| Only entries with `outcome in {success, success_with_retries}` and age `<= 90d` | — |

## Algorithm

1. **Cluster.** Group KB entries by `(task_signature, tag-set)`. Tag sets are compared as Jaccard similarity; clusters merge when `J >= 0.6`. A cluster must contain at least 5 entries to be considered.
2. **Gate.** Keep a cluster only if:
   - `seen_count >= 5`, and
   - `mean(QualityScore) >= 85`.
3. **Derive default plan.** Take the modal tool sequence across the cluster (ties broken by most recent). Drop any tool that appears in fewer than 60% of member runs; record the dropped tools in the candidate as optional steps.
4. **Derive template.** Extract the cluster's common instruction skeleton, replacing run-specific literals with `{{placeholders}}`. Placeholders are named after the slot's role (`{{repo}}`, `{{query}}`, `{{target_env}}`).
5. **Measure cost.** Record `mean_latency_ms`, `p95_latency_ms`, `mean_token_cost` over the cluster.
6. **Emit.** Write one candidate per surviving cluster to `proposals/playbooks/*.md`.
7. **Register.** Call `sysctl playbook list` to confirm registration, then `sysctl playbook approve <id>` / `sysctl playbook reject <id>` per the review outcome. Unreviewed candidates expire after 14 nightly runs.

## Candidate file format

`proposals/playbooks/<task_signature>__<cluster_hash>.md`

```markdown
---
id: pb-2f81c3
signature: repo.triage_and_patch
tags: [repo, triage, patch]
seen_count: 17
mean_quality: 91.4
mean_latency_ms: 4820
p95_latency_ms: 9100
mean_token_cost: 6120
status: proposed
proposed_at: 2024-06-11T03:00:00Z
---

## Default plan

1. `kb.search` — {{query}}
2. `repo.read` — {{repo}}
3. `repo.patch` — {{repo}}
4. `test.run` — {{repo}}

Optional (dropped, present in <60% of runs): `lint.run`

## Template

{{instruction_skeleton}}

## Measured cost

mean latency 4.8s (p95 9.1s), mean 6.1k tokens over 17 runs.
```

## Registration commands

```bash
sysctl playbook list                 # all candidates, proposed and approved
sysctl playbook approve pb-2f81c3    # promote to approved set
sysctl playbook reject  pb-2f81c3    # discard, keep for audit
```

## Injection into the planner

Approved playbooks are injected into the planner's system prompt. On each turn the planner computes the incoming `task_signature`; if an approved playbook matches, its template and default plan are inserted as a block:

```
<playbook id="pb-2f81c3" signature="repo.triage_and_patch"
          seen=17 quality=91.4 cost="4.8s / 6.1k tok">
... template and default plan ...
</playbook>
```

The planner may deviate from the default plan but must record the deviation; deviations feed back into the KB and are re-accumulated by the next nightly run. At most 3 playbooks are injected per turn, ranked by `mean_quality * log(seen_count)`.

## Failure modes

- **Empty cluster set:** no candidates emitted; run logs `no clusters >= 5`.
- **Ambiguous modal sequence:** candidate is written with `status: proposed` and a `# AMBIGUOUS` marker; it is not auto-approved.
- **Duplicate signature:** a new candidate supersedes the prior one; the prior is marked `superseded_by`.