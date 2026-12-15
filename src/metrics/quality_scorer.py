# Per-Task Quality Scoring (4-Axis), Efficiency Score, `quality_scores` Persistence & Dashboard Trend

## 1. Purpose

Task status (`success` / `failure`) is a binary signal that misses the common case where a
task *technically* completes but produces an incorrect, expensive, slow, unconfident, or
immediately-undone result. This change **replaces the binary success flag as the primary quality
signal** with a **4-axis quality score computed per task**, where every axis is graded on a
**`0.0`–`1.0`** scale:

1. `goal_completion` — validator outcome (`verify_goal`), falling back to model self-critique
2. `efficiency` — latency, token/API cost, retry count, and tool-call count normalized against a
   **knowledge-base baseline for the same `task_type`**, yielding a derived `efficiency_score`
3. `confidence` — model self-report, tracked for calibration against realized correctness and
   later human override
4. `rework` — retries, edits, or immediate re-submission of the same request/artifact

Every task run records the raw efficiency inputs — **`latency_ms`, `tokens_in`, `tokens_out`,
`api_cost_usd`, `retry_count`, `tool_call_count`** — so the derived score is always auditable and
recomputable.

Tasks whose `efficiency_score` is **`< 0.5`** while the task nonetheless reported `success` are
flagged as **`successful but wasteful`** and appended to **`metrics/anomalies.jsonl`**.

Scores are computed by `score_task(task) -> QualityScore`, persisted to the `quality_scores`
table, surfaced through the **`metrics quality --window 7d`** CLI command, and rendered in a
dashboard widget showing the **7-day trend per axis** with drill-down to the **lowest-scoring 10
tasks** and the **top wasteful tasks by `efficiency_score`**.

A single composite score is emitted alongside the axes. Any task whose composite score is
**`< 0.6`** is flagged into `kb/pending/` as a candidate **`gotcha`** entry — *even when the task
technically succeeded* —