# Retrospective Agent

## 1. Overview

The **retrospective** agent is a scheduled, read-mostly analysis agent that closes the loop between
task execution and backlog grooming. Once per week it reads the trailing 7 days of task records,
computes volume, latency, and cost distributions, clusters the week's work by `task_type` and input
signature, detects whether the self-improvement loop is actually compounding, and emits three
concrete improvement proposals in the canonical backlog shape.

A **nightly** variant runs the same loop over a rolling window every night. It reads telemetry and
knowledge entries, clusters failures / unverified / low-score tasks by `error_class` and
`task_type`, and writes `data/reports/retro-YYYY-MM-DD.md` with the top 3 recurring issues, 3
proposed changes, and a draft knowledge entry per recurring pattern.

It never mutates task records and never mutates prompt files. Its only writes are the report file
and an append to the `proposals` table (plus, with `--emit-proposals`, the backlog inbox). Nothing a
retrospective proposes is ever applied automatically — see §7.

---

## 2. Agent definition

```yaml
# agents/retrospective.yaml
name: retrospective
kind: analysis
schedule:
  type: cron
  expr: "0 6 * * 1"          # 06:00 every Monday
  timezone: local            # inherits from runtime config
  catch_up: skip             # do not backfill missed runs; next Monday wins
  lock: reports/.retrospective.lock
window:
  days: 7
  anchor: "00:00 Monday"     # [prev Monday 00:00, this Monday 00:00)
inputs:
  tasks: task_store          # 7 days of task records
  prompts: prompts/          # target files for prompt-tweak proposals
  kb: knowledge/             # existing playbooks, for dedupe
  backlog: backlog/inbox.md  # for dedupe of prior proposals
outputs:
  report: "reports/retro-{iso_year}-W{iso_week}.md"   # e.g. retro-2025-W07.md
  proposals: proposals/proposals.db                   # status: open|accepted|rejected
  inbox_append: backlog/inbox.md                      # only with --emit-proposals
clustering:
  keys: [task_type, input_signature]
  input_signature: "sha1(normalize(args_schema + tool_set))"
  min_cluster_size: 3
  merge_threshold: 0.85      # Jaccard similarity over normalized signatures
ranking:
  score: "volume * (1 - avg_rubric_score)"
  secondary: p95_latency_ms
  top_n: 3
proposal_types: [prompt_tweak, new_tool, kb_playbook]
permissions:
  read: [task_store, prompts/, knowledge/, backlog]
  write: [reports/, proposals/, backlog/inbox.md]
limits:
  max_proposals: 3
  min_samples_for_percentile: 5
  min_samples_for_compounding: 10
  max_task_ids_per_proposal: 25
```

Register via the `schedule` task:

```bash
scheduler add --job weekly-retro --cron "0 6 * * 1"
```

---

## 3. Analysis pipeline

Each run executes five stages in order. Every stage is a pure function of the window's task
records; failures in a stage abort the run without partial writes.

### 3.1 Ingest

Pull all task records whose `started_at` falls in `[prev Monday 00:00, this Monday 00:00)`.
Records missing `rubric_score` are retained for volume and latency statistics but excluded from
score-derived ranking; the report states the excluded count explicitly.

### 3.2 Cluster

Group tasks by `task_type`, then sub-group each type by `input_signature` — a hash over the
normalized argument schema and tool set of the call. Signatures with Jaccard similarity ≥
`merge_threshold` are merged so that near-identical invocations collapse into one cluster.
Clusters below `min_cluster_size` are reported as a single `long_tail` bucket and are never
eligible for proposal generation.

### 3.3 Rank

Two independent rankings are computed over clusters:

| Ranking | Metric | Reads as |
| --- | --- | --- |
| Primary | `volume * (1 - avg_rubric_score)` | "how much do we lose here?" |
| Secondary | `p95_latency_ms` | "where is it slow?" |

A cluster enters the candidate set if it places in the top 3 of **either** ranking. Candidates are
then merged into a single list, primary ranking first, and truncated to `top_n: 3`. Clusters that
top both lists are flagged `compound` in the report.

### 3.4 Detect compounding

Compare this week's median rubric score and p95 latency against the trailing 4 weeks for the same
`task_type`. Requires `min_samples_for_compounding` samples per comparison; otherwise the section
reports `insufficient_samples` rather than a trend. A week where scores are flat or declining while
volume rises is reported as a **stalled loop**, which is itself a proposal trigger.

### 3.5 Propose

For each of the top 3 clusters, select one proposal type by the decision rules in §4 and emit a
proposal with supporting task IDs.

---

## 4. Proposal generation

Each proposal carries exactly one of three types, chosen by the cluster's dominant failure signal:

**`prompt_tweak`** — chosen when rubric scores are low but latency is normal and the dominant
`error_class` is instruction-following (wrong format, missing constraint, scope drift). The
proposal names the target prompt file, quotes the offending clause, and states the replacement.
Supporting task IDs are the lowest-scoring members of the cluster.

**`new_tool`** — chosen when latency is high *and* the cluster repeatedly invokes the same tool
sequence. The proposal specifies the tool's signature and the sequence it collapses. Supporting
task IDs are the highest-p95 members of the cluster.

**`kb_playbook`** — chosen when the cluster's failures are heterogeneous but recur across sessions.
The proposal is a draft playbook entry; supporting task IDs are one representative per distinct
`error_class` in the cluster.

Every proposal record contains:

```yaml
id: prop-202

---

## 8. Nightly `retro` agent

The weekly agent above is too coarse for fast-moving work. A **nightly** variant runs the same
read-only analysis over a single day and writes durable, queryable insight records into the
knowledge base instead of backlog proposals. It is the low-latency half of the self-improvement
loop: the weekly agent decides *what to change*, the nightly agent decides *what is repeating*.

### 8.1 Agent definition

```yaml
# agents/retro-nightly.yaml
name: retro
kind: analysis
schedule:
  type: cron
  expr: "0 2 * * *"          # 02:00 every night
  timezone: local
  catch_up: skip
  lock: reports/.retro-nightly.lock
window:
  days: 1                    # the just-closed day, [00:00, 24:00) local
inputs:
  traces: task_store         # the day's task traces (spans, tool calls, rubric scores)
  telemetry: telemetry/      # latency + cost counters
  kb: knowledge/base.jsonl   # existing insights, for dedupe
outputs:
  report