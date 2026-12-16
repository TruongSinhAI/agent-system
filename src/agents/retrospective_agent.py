# Retrospective Agent

## 1. Overview

The **retrospective** agent is a scheduled, read-mostly analysis agent that closes the loop between
task execution and backlog grooming. Once per week — every Monday at 09:00 — it reads the trailing
7 days of task records and the knowledge base diffs produced in the same window, computes volume,
latency, and cost distributions, clusters the week's work by `task_type` and input signature,
detects whether the self-improvement loop is actually compounding, and emits a report at
`reports/retro-<date>.md` containing:

1. a `task_type` frequency histogram,
2. the top 5 most-retrieved knowledge entries,
3. every `kb_gap` task (novel types with no KB coverage),
4. efficiency outliers drawn from the telemetry layer, and
5. a ranked list of 3 proposed new knowledge entries or rule changes.

The report is **piped to a review queue**, never auto-applied. Only suggestions a human accepts are
logged back into `knowledge/base.jsonl` with the tag `retro`.

A **nightly** variant runs the same loop over a rolling window every night. It reads telemetry and
knowledge entries, clusters failures / unverified / low-score tasks by `error_class` and
`task_type`, and writes `data/reports/retro-YYYY-MM-DD.md` with the top 3 recurring issues, 3
proposed changes, and a draft knowledge entry per recurring pattern.

A second, lighter **nightly metrics** agent runs at 03:00 (§9) over `metrics/history.db` and the
last 24h of task logs, and publishes the five slowest and five highest-retry task types plus a KB
growth delta and three ranked suggestions.

A **daily** `RetrospectiveAgent` (§10) runs at 02:00 over `metrics/daily.jsonl` and the last 24h of
task logs, emits `reports/retro-YYYY-MM-DD.md` with day-over-day deltas and signature-level retry /
verification signals, and writes up to 3 proposed rule changes to `config/rules/proposed/` for human
approval.

It never mutates task records and never mutates prompt files. Its only writes are the report file,
an append to the review queue, and — for accepted suggestions only — an append to
`knowledge/base.jsonl` tagged `retro`. Nothing a retrospective proposes is ever applied
automatically — see §7.

---

## 2. Agent definition

```yaml
# agents/retrospective.yaml
name: retrospective
kind: analysis
schedule:
  type: cron
  expr: "0 9 * * 1"          # 09:00 every Monday
  timezone: local            # inherits from runtime config
  catch_up: skip             # do not backfill missed runs; next Monday wins
  lock: reports/.retrospective.lock
window:
  days: 7
  anchor: "00:00 Monday"     # [prev Monday 00:00, this Monday 00:00)
inputs:
  tasks: task_store          # 7 days of task records
  kb_diffs: knowledge/diffs/ # KB additions/edits within the window
  prompts: prompts/          # target files for prompt-tweak proposals
  kb: knowledge/             # existing playbooks, for dedupe
  telemetry: metrics/history.db   # latency / retry / token-cost outliers
  backlog: backlog/inbox.md  # for dedupe of prior proposals
outputs:
  report: "reports/retro-{iso_date}.md"   # e.g. retro-2025-02-17.md
  review_queue: queue/reviews.jsonl       # every proposal, status: pending
  proposals: proposals/proposals.db       # status: open|accepted|rejected
  accepted_log: knowledge/base.jsonl      # append-only, tag: retro
  inbox_append: backlog/inbox.md          # only with --emit-proposals
report_sections:
  - task_type_histogram
  - top_retrieved_kb_entries   # top_n: 5
  - kb_gap_tasks               # all, unfiltered
  - efficiency_outliers        # from telemetry layer
  - ranked_proposals           # top_n: 3
review:
  mode: queue                  # never auto-apply
  auto_apply: false
  accept_command: "retro accept <proposal_id>"
clustering:
  keys: [task_type, input_signature]
  input_signature: "sha1(normalize(args_schema + tool_set))"
  min_cluster_size: 3
  merge_threshold: 0.85      # Jaccard similarity over normalized signatures
ranking:
  score: "volume * (1 - avg_rubric_score)"
  secondary: p95_latency_ms
  top_n: 3
proposal_types: [kb_entry, rule_change, prompt_tweak, new_tool, kb_playbook]
permissions:
  read: [task_store, prompts/, knowledge/, knowledge/diffs/, metrics/history.db, backlog]
  write: [reports/, queue/reviews.jsonl, proposals/, knowledge/base.jsonl, backlog/inbox.md]
limits:
  max_proposals: 3
  min_samples_for_percentile: 5
  min_samples_for_compounding: 10
  max_task_ids_per_proposal: 25
```

Register via the `schedule` task:

```bash
scheduler add --job weekly-retro --cron "0 9 * * 1"
```

---

## 3. Analysis pipeline

Each run executes seven stages in order. Every stage is a pure function of the window's task
records and KB diffs; failures in a stage abort the run without partial writes.

### 3.1 Ingest

Pull all task records whose `started_at` falls in `[prev Monday 00:00, this Monday 00:00)`, plus
every KB diff recorded in the same window. Records missing `rubric_score` are retained for volume
and latency statistics but excluded from score-derived ranking; the report states the excluded
count explicitly.

### 3.2 Cluster

Group tasks by `task_type`, then sub-group each type by `input_signature` — a hash over the
normalized argument schema and tool set of

## 10. Daily RetrospectiveAgent (02:00)

A lightweight companion to the weekly retrospective. It runs every night at 02:00, reads
`metrics/daily.jsonl` plus the trailing 24h of task logs, and writes a same-day report to
`reports/retro-YYYY-MM-DD.md`. It never mutates task records, never mutates `config/rules/` outside
the `proposed/` directory, and never auto-applies a rule.

### 10.1 Agent definition

```yaml
# agents/retro-daily.yaml
name: RetrospectiveAgent
kind: analysis
schedule:
  type: cron
  expr: "0 2 * * *"           # 02:00 daily
  timezone: local
  catch_up: skip
  lock: reports/.retro-daily.lock
window:
  hours: 24                   # [yesterday 02:00, today 02:00)
  compare_against: previous   # prior 24h window, same anchor
inputs:
  daily_metrics: metrics/daily.jsonl   # one JSON object per day
  tasks: task_store                    # last 24h of task logs
outputs:
  report: "reports/retro-{iso_date}.md"
  proposed_rules: config/rules/proposed/   # one file per proposal, status: pending
  decision_log: reports/retro-decisions