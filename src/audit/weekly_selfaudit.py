# `audit weekly` — self-audit command

Produces `reports/self-audit-<week>.md` (week = ISO year-week, e.g. `2025-W07`), runs five checks, assigns a grade per check, appends a one-line trend row to `reports/audit_trend.csv`, and is scheduled weekly by cron.

## Usage

```
audit weekly [--week <YYYY-Wnn>] [--since <date>] [--json] [--no-cron] [--dry-run]
```

- `--week` overrides the reporting week (default: the ISO week that just closed).
- `--json` also writes `reports/self-audit-<week>.json` with the same data for dashboards.
- `--no-cron` skips idempotent cron registration.
- `--dry-run` prints the report to stdout, writes nothing.

Exit code: `0` if all checks grade `A`–`C`, `1` if any check grades `D`–`F`, `2` on data/IO error.

## Grade scale (per check)

| Grade | Meaning |
|---|---|
| A | Target met or exceeded, no caveats |
| B | Target met, minor caveat or thin sample |
| C | Near target, watch item |
| D | Target missed |
| F | Target missed badly, or data too broken to judge |

Overall grade = worst check grade, escalated one step if two or more checks are `D`.

## Check 1 — metric integrity

Window: last 7 completed days, per day.

- Pass condition: `success_rate == 100.0%` **and** `failed_tasks == 0` for all 7 days.
- If both hold all 7 days → grade `B` and flag `too good, verify detector`. A perfect week is treated as a detector hypothesis, not a win: the detector may be swallowing failures, mis-parsing status, or the success predicate may be vacuously true.
- Any day with `failed_tasks > 0` or `success_rate < 100.0%` → grade `A` (failures are being observed) and list the offending days.
- Days with zero executed tasks are reported as `no-sample`, not as passes; if ≥3 of 7 days are `no-sample`, grade `C` with flag `sparse window`.
- Report fields: per-day `success_rate`, `failed_tasks`, `executed`, plus the flag string.

## Check 2 — knowledge base growth rate

- `growth_rate = entries_added_in_week / tasks_executed_in_week`.
- Target: `> 0.5%`.
- Grades: `> 1.0%` → `A`; `> 0.5%` → `B`; `> 0.2%` → `C`; `> 0%` → `D`; `0%` → `F`.
- Report fields: `entries_added`, `tasks_executed`, `growth_rate`, target, and the 4-week rolling growth rate for context.

## Check 3 — duplicate-task detector

- Cluster traces by `input_hash` (stable hash of the normalized task input).
- Any cluster with `count >= 2` is repeat work. Report clusters sorted by `count * avg_cost` descending, top 20.
- For each cluster report: `input_hash`, `count`, `task_type`, first/last seen, total cost, and the recommended fix — `cache` if inputs are byte-identical and results are deterministic, `template` if inputs vary only in a small parameter set (report the parameter cardinality), `merge` if the same task_type is being re-derived.
- Grades: no clusters → `A`; repeat cost `< 1%` of week cost → `B`; `< 5%` → `C`; `< 15%` → `D`; `>= 15%` → `F`.

## Check 4 — dead-path detector

- Window: 14 days.
- Any registered `task_type` with `executions == 0` in the window is a dead path.
- Report: `task_type`, `registered_at`, `last_executed`, `age_days`, and whether it has any cached hits (a dead path still serving cache is marked `warm-cache`, not removed).
- Grades: 0 dead paths → `A`; 1–2 → `B`; 3–5 → `C`; 6–10 → `D`; `> 10` or `> 25%` of registered types → `F`.

## Check 5 — top-cost task_types with optimization

- Rank `task_types` by total cost over the week, top 5.
- Per row: `task_type`, `executions`, `total_cost`, `share_of_week_cost`, `avg_cost`, `p95_cost`, and one concrete `suggested_optimization` drawn from: cache identical inputs (from check 3), template the parameterized variant, batch N calls into one, downgrade model/tier for low-stakes inputs, add a cheap pre-filter, retire (cross-reference check 4).
- Grades: top-5 share `< 50%` of week cost → `A`; `< 70%` → `B`; `< 85%` → `C`; `< 95%` → `D`; `>= 95%` → `F` (single-path cost concentration).

## Report format — `reports/self-audit-<week>.md`

```markdown
# Self-audit <week>
Generated: <timestamp> · Window: <start>.. <end> · Overall grade: <grade>

| # | Check | Grade | Headline |
|---|-------|-------|----------|
| 1 | Metric integrity | B | too good, verify detector |
| 2 | KB growth rate | C | 0.31% vs 0.5% target |
| 3 | Duplicate tasks | D | 12.4% of cost is repeat work |
| 4 | Dead paths | B | 2 types idle 14d |
| 5 | Top-cost types | A | top-5 = 41% of cost |

## 1. Metric integrity
... per-day table, flags ...
## 2. Knowledge base growth
...
## 3. Duplicate-task clusters
...
## 4. Dead paths
...
## 5. Top-5 cost task_types
...
## Actions
- [ ] ...
```

## Trend append — `reports/audit_trend.csv`

Append one line per run, header created if the file does not exist:

```csv
week,generated_at,overall_grade,metric_integrity,kb_growth_rate,duplicate_cost_pct,dead_paths,top5_cost_share,entries_added,tasks_executed
2025-W07,2025-02-16T03:00:00Z,B,C,D,12.4,2,41.0,118,37900
```

Values are the same numbers printed in the report; grades are single letters. Never rewrite existing rows — append only.

## Cron schedule

Registered idempotently by the command (marker comment `# audit-weekly`), Sunday 03:00 local, after the weekly rollup:

```cron
0 3 * * 0  cd <project> && audit weekly --no-cron >> reports/audit.log 2>&1  # audit-weekly
```

`--no-cron` inside the cron entry prevents re-registration churn. If