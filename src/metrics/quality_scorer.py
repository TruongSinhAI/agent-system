```markdown
# Per-Task Quality Scoring (4-Dimension), Quality Reporting & Alerts

## 1. Purpose

Task status (`success` / `failure`) is a binary signal that misses the common case where a
task *technically* completes but produces an incomplete, expensive, slow, retry-heavy, or
low-confidence result. This change **replaces the binary success flag as the primary quality
signal** with a **4-dimension quality score per task**, where every dimension is graded on a
**0–100** scale:

1. `outcome_completeness` — were all requested sub-goals met?
2. `efficiency` — tokens / latency / tool-calls vs. the rolling p50 for that `task_type`
3. `retries` — count of self-corrections
4. `confidence` — model self-report

Scores are produced by `score_task(task) -> QualityScore`, persisted to
`metrics/quality.jsonl`, surfaced through the `score --since 7d` CLI flag, and rolled up into a
`quality_report` section that prints per-task-type averages with a week-over-week delta. The
report **alerts when any task type's mean drops by more than 15 points**.

---

## 2. Quality Model

### 2.1 Dimensions

| Key | Signal | Range | Weight (default) |
|-----|--------|-------|------------------|
| `outcome_completeness` | All requested sub-goals met | `0`–`100` | `0.40` |
| `efficiency` | Tokens / latency / tool-calls vs. rolling p50 for `task_type` | `0`–`100` | `0.25` |
| `retries` | Count of self-corrections | `0`–`100` | `0.15` |
| `confidence` | Model self-report | `0`–`100` | `0.20` |

Every dimension is an integer in `0..100`. `100` is always "best".

### 2.2 Dimension definitions

**`outcome_completeness` (O)** — the fraction of the task's declared sub-goals that were met.
Each sub-goal in `task.subgoals` is resolved by the validator chain to `met` / `partial` /
`unmet`; `partial` counts as `0.5`. Sub-goals may carry an `importance` multiplier
(default `1.0`), so:

```
O = 100 * Σ(importance_i * credit_i) / Σ(importance_i)
```

If a task declares no sub-goals, `O` falls back to the blocking-validator pass rate. A task
with any blocking sub-goal `unmet` is capped at `60` regardless of the arithmetic, so that
"mostly done, missed the point" never scores as a clean win.

**`efficiency` (E)** — a comparison against the rolling p50 baseline for the task's
`task_type`, tracked over the trailing 30 days. Three sub-signals are compared independently:
token cost, wall-clock latency, and tool-call count. For each, the ratio `r = actual / p50`
is mapped to a `0..100` sub-score:

| `r` (actual / p50) | sub-score |
|--------------------|-----------|
| `<= 1.0` | `100` |
| `1.0 – 2.0` | linear `100 → 60` |
| `2.0 – 4.0` | linear `60 → 20` |
| `> 4.0` | `0` |

`E` is the mean of the three sub-scores. If no p50 baseline exists yet for the `task_type`
(fewer than 10 scored runs), `E` is `null` and excluded from the rollup rather than silently
penalised.

**`retries` (R)** — the count of self-corrections recorded for the task (re-plans, re-runs of
a failed step, validator-driven retries). Zero self-corrections scores `100`; each additional
self-correction costs `100 / (1 + k)` relative to a configurable `quality.retries.soft_cap`
(default `3`):

```
R = 100 / (1 + retries / soft_cap)   → 0 retries = 100, 3 = 25, 6 = 10
```

**`confidence` (F)** — the model's own self-reported confidence for the completed task,
normalised from `[0.0, 1.0]` to `0..100`. If the task did not produce a self-report, `F` is
`null` and excluded from the rollup.

### 2.3 Composite rollup

`QualityScore.overall` is the weighted mean of the **non-null** dimensions, with weights
renormalised over the dimensions that actually contributed:

```
overall = Σ(weight_d * score_d for d in present) / Σ(weight_d for d in present)
```

The set of present dimensions and their weights are recorded alongside the score so that a
rollup computed from two dimensions is never mistaken for one computed from four.

---

## 3. API

```python
@dataclass(frozen=True)
class QualityScore:
    task_id: str
    task_type: str
    outcome_completeness: int | None   # 