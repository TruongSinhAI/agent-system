# Quality Score: 0–100 Composite per Task, `metrics/quality_scores` Persistence, `quality_trend` & Dashboard Trend Alert

## 1. Purpose

Success rate is saturated at 100% and no longer discriminates between tasks. A task that reports
`success` may still have failed half its verification checks, burned three times the token budget for
its class, required two human interventions, shipped an incomplete artifact set, or never verified
itself at all. The binary success/failure signal is therefore **replaced** by a **0–100 composite
Quality Score** computed per task from five normalized components:

- **correctness** — verification checks passed / total
- **efficiency** — tokens + wall-clock vs. a rolling 30-day p50 for that task class
- **autonomy** — retries + human interventions, lower is better
- **artifact completeness** — expected outputs present
- **confidence** — self-verified vs. unverified

```
quality_score = 0.35 * correctness
              + 0.15 * efficiency
              + 0.20 * autonomy
              + 0.20 * artifact_completeness
              + 0.10 * confidence
```

Every component is normalized to **0–100** before weighting; no rescaling is applied after. Scores
are persisted to the `metrics/quality_scores` table, aggregated into a `quality_trend` field on the
daily summary, and surfaced as a dashboard line chart with a 7-day moving average that alerts when
the moving average drops more than 15%.

## 2. `score_task`

`score_task` is a single-pass, side-effect-free module. It never mutates task state, never raises on
malformed input, and never changes a run's `success` verdict — the composite is an observability
signal, not a gate.

```python
def score_task(task_output: TaskOutput, task_class: str, baseline: ClassBaseline) -> QualityScore: ...

@dataclass(frozen=True)
class QualityScore:
    quality_score: float                      # 0.0–100.0, one decimal place
    correctness: float                        # 0.0–100.0
   