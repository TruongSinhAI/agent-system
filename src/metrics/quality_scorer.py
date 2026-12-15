# Quality Scoring: `QualityScorer`, `metrics/quality.jsonl`, `quality_summary.py`, and First-Class Dashboard Metrics

## 1. Purpose

Success rate is saturated at 100% and no longer discriminates between tasks. A task that reports
`success` may still have retried three times, emitted an artifact that fails its own output contract,
or produced a different answer when re-run. The binary success/failure flag is therefore **kept
unchanged** — it remains the gate — and a **per-task Quality Score in 0–100** is computed alongside it,
independent of that flag, from a weighted blend of four signals:

- **(a) retry pressure** — `retry_count`, `0 retries = 1.0`, exponentially decaying
- **(b) output validation** — schema / regex / length checks declared per task type
- **(c) self-consistency** — re-run comparison on a 5% random sample
- **(d) feedback** — human or agent critique signal, when present

Scores are written by the task completion hook to `metrics/quality.jsonl`, aggregated daily by
`metrics/quality_summary.py` (p50, p95, retry rate, `silent_failure_estimate`), and surfaced on the
dashboard as the first-class metrics `quality_score` and `silent_failure_rate`.

> This section supersedes the earlier five-component composite (correctness / efficiency / autonomy /
> artifact completeness / confidence) and the `metrics/quality_scores` table. The composite is not
> implemented; the schema below replaces it.

## 2. `QualityScorer`

`QualityScorer` is a single-pass, side-effect-free component. It never mutates task state, never
raises on malformed input, and never changes a run's `success` verdict — the quality score is an
observability signal, not a gate.

```python
RETRY_DECAY = 0.5          # 0 retries -> 1.0, 1 -> 0.5, 2 -> 0.25, 3 -> 0.125
CONSISTENCY_SAMPLE_RATE = 0.05

WEIGHTS = {
    "retry":       0.25,
    "validation":  0.40,
    "consistency": 0.25,
    "feedback":    0.10,
}

@dataclass(frozen=True)
class QualityBreakdown:
    quality_score: float                       # 0.0–100.0, one decimal place
    retry_component: float                     # 0.0–1.0, always present
    validation_component: Optional[float]      # 0.0–1.0, None if no checks declared
    consistency_component: Optional[float]     # 0.0–1.0, None if not sampled
    feedback_component: Optional[float]        # 0.0–1.0, None if no signal
    validation_passed: int
    validation_total: int
    sampled_for_consistency: bool
    weights_applied: Dict[str, float]          # renormalized, sums to 1.0

class QualityScorer:
    def __init__(self, checks: CheckRegistry, feedback: FeedbackSource) -> None: ...

    def score(self, task_output: