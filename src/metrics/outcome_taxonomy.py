# Task Outcome Telemetry & Reporting

## 1. Outcome Classification

The binary `success` / `failure` boolean has been retired. A 100.0% success rate with 0 failures over a 7-day window is a **measurement signal, not a quality signal** — it indicates that the classification boundary was never exercised, not that the work was good.

Every task run terminates in exactly one of five outcomes:

| Outcome | Definition | Counts toward "headline rate"? |
|---|---|---|
| `full_success` | Task completed in a single attempt; output complete; confidence ≥ 0.85; no human edits. | Yes |
| `success_with_retries` | Task completed, but required ≥ 1 retry (tool error, re-plan, re-prompt, or self-correction). Output complete. | Yes |
| `degraded` | Task returned output, but output is incomplete, truncated, low-confidence (< 0.85), or required human edits after delivery. | Partially — reported separately |
| `timeout` | Task exceeded its wall-clock or step budget and was killed. No usable output. | No |
| `failure` | Task terminated with an explicit error, or produced output that failed its own verification step. | No |

**Classification rules**

- `degraded` takes precedence over `full_success` and `success_with_retries` whenever `confidence_score < 0.85` **or** `human_edits_after > 0`.
- `timeout` is never silently collapsed into `failure`; a timeout spike means a capacity or budget problem, not a correctness problem.
- Outcomes are assigned by the runtime, not by the agent under test.
- The legacy boolean is derived, for backwards compatibility only, as `success = outcome IN (full_success, success_with_retries)`. It must not be used as the primary dashboard metric.

## 2. Required Per-Task Telemetry

Every task record must carry the following fields. `null` is permitted only where explicitly noted.

| Field | Type | Required | Notes |
|---|---|---|---|
| `outcome` | enum | Yes | `full_success` \| `success_with_retries` \| `degraded` \| `timeout` \| `failure` |
| `duration_ms` | int | Yes | Wall-clock milliseconds from task start to terminal state, including retries and backoff. |
| `token_cost` | float | Yes | Total billed cost in USD across all model calls in the task, including retries and discarded attempts. |
| `retry_count` | int | Yes | `0` for a clean single-attempt run. Counts re-plans and tool-level retries. |
| `human_edits_after` | int \| null | Yes (nullable) | Count of edits a human made to the delivered output. `null` = not yet reviewed; `0` = reviewed, no changes. |
| `confidence_score` | float | Yes | Self-assessed 0.0–1.0 completion confidence, emitted by the agent at terminal state. |

Optional but recommended: `attempt_count` (= `retry_count + 1`), `steps`, `tools_called`, `first_token_ms`, `model`, `task_class`.

**Backfill note:** records predating this schema have `outcome = null` and must be excluded from outcome-distribution charts rather than back-filled as `full_success`.

## 3. Daily Report

The headline success percentage is **no longer the primary metric**. The daily report leads with distribution and latency/cost percentiles.

### 3.1 Outcome distribution

Counts and percentages for all five outcomes, with day-over-day deltas:

```
full_success           412  54.3%   ▼ 3.1%
success_with_retries   221  29.1%   ▼ 1.4%
degraded                89  11.7%   ▲ 2.8%
timeout                 22   2.9%   ▲ 1.1%
failure                 15   2.0%   ▼ 0.6%
                        ───
total                  759
```

Derived rates:
- **Retry rate** = tasks with `retry_count > 0` / total tasks
- **Degradation rate** = `degraded` / total tasks
- **Effective completion rate** = (`full_success` + `success_with_retries`) / total tasks — reported alongside, never alone

### 3.2 Latency (`duration_ms`)

- **p50**, **p95**, **p99** latency, in seconds
- Reported per outcome class, and per task class where volume permits (`n ≥ 30`)
- Timeout tasks are shown separately; they censor the distribution and will otherwise depress p95

```
p50    14.2s
p95    186.4s
p99    402.1s
```

### 3.3 Cost

- **Cost per task** = mean `token_cost`, plus **p50** and **p95** cost per task
- **Total daily spend** and cost share by outcome class
- **Cost of rework** = `token_cost` spent on tasks whose outcome is `degraded`, `timeout`, or `failure`

### 3.4 Retries & quality

- **Retry rate** and mean `retry_count` among retried tasks
- Distribution of `retry_count` (0, 1, 2, 3+)
- **Mean `confidence_score`** and the share of tasks below the 0.85 threshold
- **Human-edit rate** = share of tasks with `human_edits_after > 0`, plus mean edit count on reviewed tasks only

### 3.5 Review coverage

Because `human_edits_after` is nullable, the report must state review coverage explicitly:

```
Reviewed: 203 / 759 (26.7%)
Unreviewed: 556 (73.3%)  — excluded from human-edit rate
```

Low review coverage must be flagged, not hidden; a human-edit rate computed on a small reviewed sample is not comparable day to day.

## 4. Alerting

Replace the single "success rate dropped" alert with:

- `degraded` rate > 15% over any rolling 24h
- `timeout` rate > 5% over any rolling 24h
- p95 `duration_ms` > 2× the trailing 14-day p95
- Cost per task > 1.5× the trailing 14-day mean
- Retry rate > 30% over any rolling 24h
- Human-edit rate > 20% among reviewed tasks (only when coverage ≥ 100 reviews/day)

## 5. Migration

1. Emit the new schema in shadow mode alongside the legacy boolean for 7 days.
2. Validate that `outcome` is non-null for 100% of new records and that derived `success` matches the legacy field on the `full_success` + `success_with_retries` subset.
3. Cut the dashboard over to outcome distribution + p50/p95 + cost per task + retry rate.
4. Archive the legacy boolean; do not delete it, so historical comparisons remain reconstructable.