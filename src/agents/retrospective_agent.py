# Retrospective Agent

## 1. Overview

The **retrospective** agent is a scheduled, read-mostly analysis agent that closes the loop between
task execution and backlog grooming. Once per week it reads the trailing 7 days of task records,
computes volume, latency, and cost distributions, detects whether the self-improvement loop is
actually compounding, and emits three concrete improvement proposals in the canonical backlog shape.

A **nightly** variant runs the same loop over a rolling window every night. It reads telemetry and
knowledge entries, clusters failures / unverified / low-score tasks by `error_class` and
`task_type`, and writes `data/reports/retro-YYYY-MM-DD.md` with the top 3 recurring issues, 3
proposed changes, and a draft knowledge entry per recurring pattern.

It never mutates task records. Its only writes are the report file and (optionally) an append to
the backlog inbox. Nothing a retrospective proposes is ever applied automatically — see §7.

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
  backlog: backlog/inbox.md  # for dedupe of prior proposals
outputs:
  report: "reports/{iso_year}-W{iso_week}.md"
  proposals: backlog/inbox.md   # appended only with --emit-proposals
permissions:
  read: [task_store, backlog]
  write: [reports/, backlog/inbox.md]
limits:
  max_proposals: 3
  min_samples_for_percentile: 5
  min_samples_for_compounding: 10
```

Register via the `schedule` task: