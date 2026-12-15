```markdown
# Composite Quality Score (Q-Score), Soft-Failure Detection & Quality Reporting

## 1. Purpose

Task status (`success` / `failure`) is a binary signal that misses the common case where a
task *technically* completes but produces a low-confidence, expensive, slow, or
inconsistent result. This change introduces a composite **Quality Score (0–100)** computed
per task from five orthogonal signals, persists it to `metrics/quality_scores.jsonl`, exposes
it via `kb-cli quality`, and wires it into the task-completion hook so that
low-quality-but-`success` tasks are flagged as **`soft_failures`** and surfaced in the daily
report.

---

## 2. Scoring Model

### 2.1 Components

| Key | Signal | Range | Weight (default) |
|-----|--------|-------|------------------|
| `validation` | Output validation pass/fail (validator chain for the task) | `0.0` or `1.0` | `0.40` |
| `consistency` | Self-consistency across 2 sample runs | `0.0`, `1.0`, or `null` (n/a) | `0.20` |
| `retry` | Retry count vs. allowed retries | `0.0`–`1.0` | `0.15` |
| `latency` | Latency vs. p50 baseline for `task_type` | `0.0`–`1.0` | `0.15` |
| `cost` | Token cost vs. task budget | `0.0`–`1.0` | `0.10` |

### 2.2 Component definitions

**`validation` (V)** — binary. `1.0` iff every validator in the task's validator chain
resolved to `pass`. Any `fail` on a blocking validator ⇒ `0.0`. Non-blocking validators
contribute to the `validation_detail` payload but do not zero the component (configurable via
`quality.validators.blocking_only`).

**`consistency` (C)** — binary. Both sample runs must (a) pass validation and (b) agree.
Agreement is measured by the task-type