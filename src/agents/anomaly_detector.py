## Background Agent: `anomaly-watch`

**Schedule:** hourly (cron `0 * * * *`)
**Scope:** last 7 days of task records (rolling window, recomputed each run)
**Purpose:** flag statistical anomalies, not failures. A task that succeeded but looked unlike itself is still worth surfacing.

### Signals computed per run

1. **Duration outliers** — for each `task_type`, compute the median duration over the 7-day window. Flag any run exceeding `2.5x` that median. Require a minimum of 5 prior runs of that type before flagging, so cold-start types don't produce noise.
2. **Step-count inflation** — same median treatment over `step_count`. Flag runs above `2.5x` the type median, and report the delta in absolute steps alongside the ratio.
3. **Unusual tool-call sequences** — build the n-gram (n=3) frequency table of tool-call sequences across the window. Flag any run whose trigram does not appear in the table, or appears with frequency below 1% of runs of that type.

### Output

Findings append to `reports/anomalies.md`, newest run first:

```markdown
## 2026-02-14 15:00 UTC — 3 anomalies

- `db-migration` run #4821 — duration 14m02s vs 4m10s median (3.4x)
- `db-migration` run #4821 — 41 steps vs 12 median (3.4x)
- `report-build` run #4819 — unseen trigram `read_file > shell > write_file`
```

Each entry carries task id, run id, the observed value, the baseline, and the ratio. Runs with zero findings write nothing rather than an empty section.

### Session-start summary

The top 3 findings by ratio (duration inflation first, then step inflation, then sequence novelty) are printed in the session-start summary. If the window holds fewer than 3 anomalies, print what exists. If none, print a single line confirming the window was clean.