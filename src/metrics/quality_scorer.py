# Per-Task Quality Scoring (4-Axis), `quality_scores` Persistence & Dashboard Trend

## 1. Purpose

Task status (`success` / `failure`) is a binary signal that misses the common case where a
task *technically* completes but produces an incorrect, expensive, slow, unconfident, or
immediately-undone result. This change **replaces the binary success flag as the primary quality
signal** with a **4-axis quality score computed per task**, where every axis is graded on a
**`0.0`–`1.0`** scale:

1. `goal_completion` — validator outcome (`verify_goal`), falling back to model self-critique
2. `efficiency` — tokens, tool calls, and wall time normalized against a rolling p50 baseline for
   the same task category
3. `confidence` — model self-report, tracked for calibration against realized correctness and
   later human override
4. `rework` — retries, edits, or immediate re-submission of the same request/artifact

Scores are computed by `score_task(task) -> QualityScore`, persisted to the `quality_scores`
table, surfaced through the `quality report --since 7d` CLI command, and rendered in a dashboard
widget showing the **7-day trend per axis** with drill-down to the **lowest-scoring 10 tasks**.

A single composite score is emitted alongside the axes. Any task whose composite score is
**`< 0.6`** is flagged into `kb/pending/` as a candidate **`gotcha`** entry — *even when the task
technically succeeded* — so that quietly-bad outcomes are reviewed and promoted into durable
knowledge instead of being lost behind a green status.

The binary `tasks.status` column is retained for compatibility and for run-state semantics only;
no downstream report, alert, or routing decision may read it as a quality signal.

---

## 2. Quality Model

### 2.1 Axes

| Key | Signal | Range | Weight (default) |
|-----|--------|-------|------------------|
| `goal_completion` *(alias `correctness`)* | Validator verdict via `verify_goal`, else self-critique | `0.0`–`1.0` | `0.4