# Retrospective Agent

## 1. Overview

The **retrospective** agent is a scheduled, read-mostly analysis agent that closes the loop between
task execution and backlog grooming. Once per week it reads the trailing 7 days of task records,
computes volume, latency, and cost distributions, detects whether the self-improvement loop is
actually compounding, and emits three concrete improvement proposals in the canonical backlog shape.

It never mutates task records. Its only writes are the report file and (optionally) an append to
the backlog inbox.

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

```
schedule add --name retrospective --agent retrospective --cron "0 6 * * 1"
```

---

## 3. CLI

```
agent report weekly [options]

  --week <YYYY-WW>     Report for a specific ISO week (default: the week that just ended)
  --days <n>           Override window length (default: 7)
  --out <dir>          Output directory (default: reports/)
  --stdout             Print the report instead of writing it
  --emit-proposals     Append generated proposals to backlog/inbox.md
  --dry-run            Compute everything, write nothing
  --force              Overwrite an existing report for the target week
  --quiet              Suppress progress output; print only the report path
```

Exit codes: `0` success · `1` no task records in window · `2` report exists and `--force` not passed
· `3` task store unreadable.

Example:

```
$ agent report weekly --week 2025-W07 --emit-proposals
reports/2025-W07.md  (412 tasks, 3 proposals queued)
```

---

## 4. Report format — `reports/YYYY-WW.md`

Week label uses **ISO-8601 week numbering** (Monday-anchored, `%G-W%V`).

```markdown
# Retrospective — {YYYY}-W{WW}

Window: {prev Monday} 00:00 → {this Monday} 00:00 ({N} tasks)
Prior week: {YYYY}-W{WW-1} ({M} tasks)
Generated: {timestamp} by retrospective agent

## 1. Task volume

| task_type | count | verified | unverified | canary | verify rate |
|---|---:|---:|---:|---:|---:|
| ... | ... | ... | ... | ... | ...% |
| **total** | **...** | **...** | **...** | **...** | **...%** |

Outcome classes:
- **verified** — passed the task's own verification gate.
- **unverified** — completed without a verification gate or with verification skipped.
- **canary** — ran under a canary/shadow config; excluded from production SLO math.

## 2. Latency & cost by task_type

| task_type | n | p50 dur | p95 dur | p95 cost | dur Δ p50 | dur Δ p95 | cost Δ p95 |
|---|---:|---:|---:|---:|---|---|---|
| ... | ... | 1.2s | 8.4s | $0.041 | ▼ 12% | ▼ 31% | ▲ 4% |

Δ arrows compare against the same task_type in the prior week:
- `▼ n%` improved (value decreased) · `▲ n%` regressed (value increased)
- `➖` change within ±2% (noise band)
- `NEW` task_type with no prior-week data · `—` prior week had < 5 samples

## 3. Outliers

**Top 5 slowest task types (by p95 duration)**
1. `task_type` — p95 42.1s (n=18)
...

**Top 5 most expensive task types (by p95 cost)**
1. `task_type` — p95 $0.312 (n=18)
...

## 4. Compounding candidates

Task types executed **≥ 10 times** this week. A compounding loop is confirmed when p95 duration
improved week-over-week; a flat or regressing p95 at this volume is a stuck loop.

| task_type | n | p95 this wk | p95 last wk | Δ | verdict |
|---|---:|---:|---:|---:|---|
| `refactor_module` | 23 | 6.1s | 9.4s | ▼ 35% | ✅ learning |
| `write_tests` | 17 | 11.8s | 11.6s | ➖ | 🛑 stuck loop |

- ✅ **learning** — p95 improved by > 5% WoW at ≥ 10 executions.
- 🛑 **stuck loop** — p95 unchanged (±5%) or worse at ≥ 10 executions.
- ⚠️ **insufficient** — shown for transparency but excluded from the verdict column.

Summary: {L} learning · {S} stuck · {I} insufficient samples.

## 5. Improvement proposals

Three proposals derived from the metrics above, in backlog shape.

```json
[
  {
    "type": "prompt",
    "target_file": "prompts/refactor_module.md",
    "change": "...",
    "reason": "..."
  },
  {
    "type": "tool",
    "target_file": "tools/registry.yaml",
    "change": "...",
    "reason": "..."
  },
  {
    "type": "schedule",
