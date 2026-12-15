# Per-Task Quality Scoring (4-Axis), `quality_scores` Persistence & Dashboard Trend

## 1. Purpose

Task status (`success` / `failure`) is a binary signal that misses the common case where a
task *technically* completes but produces an incorrect, expensive, slow, unconfident, or
immediately-undone result. This change **replaces the binary success flag as the primary quality
signal** with a **4-axis quality score computed per task**, where every axis is graded on a
**`0.0`–`1.0`** scale:

1. `correctness` — validator outcome, falling back to model self-critique
2. `efficiency` — duration and token cost normalized against the median for that task signature
3. `confidence` — model self-report, tracked for calibration against realized correctness
4. `user_implicit_feedback` — retries, edits, or immediate re-submission of the same request

Scores are computed by `score_task(task) -> QualityScore`, persisted to the `quality_scores`
table, surfaced through the `quality report --since 7d` CLI command, and rendered in a dashboard
widget showing the **7-day trend per axis** with drill-down to the **lowest-scoring 10 tasks**.

The binary `tasks.status` column is retained for compatibility and for run-state semantics only;
no downstream report, alert, or routing decision may read it as a quality signal.

---

## 2. Quality Model

### 2.1 Axes

| Key | Signal | Range | Weight (default) |
|-----|--------|-------|------------------|
| `correctness` | Validator verdict, else self-critique | `0.0`–`1.0` | `0.40` |
| `efficiency` | Duration + token cost vs. median for `task_signature` | `0.0`–`1.0` | `0.20` |
| `confidence` | Model self-report (calibration-tracked) | `0.0`–`1.0` | `0.15` |
| `user_implicit_feedback` | Retries / edits / immediate re-submission | `0.0`–`1.0` | `0.25` |

Every axis is a float in `[0.0, 1.0]` or `null`. `1.0` is always "best". `null` means "not
observable for this task" and is **never** treated as `0.0`.

### 2.2 Axis definitions

**`correctness` (C)** — resolved from the validator chain when one exists:

```
C = Σ(credit_i * weight_i) / Σ(weight_i)     credit: met = 1.0, partial = 0.5, unmet = 0.0
```

If the task has no validators, `C` falls back to a structured self-critique in which the model
enumerates the task's sub-go