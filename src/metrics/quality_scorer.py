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

## 3. Post-Task Quality Scorer

A post-task hook runs **after every task completion**, before the run is committed to the ledger. It
is fire-and-forget: a failure inside the hook is logged and swallowed, and never alters the task's
`success` verdict or exit code.

The hook computes the weighted blend below and appends exactly one JSON line to
`metrics/quality.jsonl`:

```json
{"task_id": "t-2024-0517-0042", "success": true, "quality_score": 87.5, "latency_ms": 4210, "retry_count": 1, "human_correction": false}
```

### 3.1 Record fields

| Field | Type | Notes |
| --- | --- | --- |
| `task_id` | str | Unique task identifier, matches the run ledger |
| `success` | bool | Copied verbatim from the run verdict; never recomputed here |
| `quality_score` | float | 0–100, one decimal place |
| `latency_ms` | int | Wall-clock task duration in milliseconds |
| `retry_count` | int | Number of retries observed for this task |
| `human_correction` | bool | True if a user edit landed within 5 minutes of completion |

### 3.2 Weighted blend

The score is a weighted sum of five components, each in `0.0–1.0`, renormalized over the components
that are actually applicable:

| Component | Weight | True when |
| --- | --- | --- |
| `output_non_empty` | 0.20 | The task produced at least one non-empty artifact |
| `schema_valid` | 0.30 | All declared schema checks pass for the task type |
| `latency_within_p95` | 0.20 | `latency_ms` ≤ the rolling p95 for that task type |
| `no_retries` | 0.20 | `retry_count == 0` |
| `no_user_edit` | 0.10 | No human correction within 5 minutes of completion |

```python
EDIT_WINDOW_MS = 5 * 60 * 1000

POST_TASK_WEIGHTS = {
    "output_non_empty":    0.20,
    "schema_valid":        0.30,
    "latency_within_p95":  0.20,
    "no_retries":          0.20,
    "no_user_edit":        0.10,
}

def post_task_quality(record: TaskRecord, p95_by_type: Dict[str, float]) -> QualityRecord:
    components = {
        "output_non_empty":   1.0 if record.artifacts else 0.0,
        "schema_valid":       1.0 if record.schema_ok else 0.0,
        "latency_within_p95": 1.0 if record.latency_ms <= p95_by_type.get(record.task_type, INF) else 0.0,
        "no_retries":         1.0 if record.retry_count == 0 else 0.0,
        "no_user_edit":       0.0 if record.edited_within(EDIT_WINDOW_MS) else 1.0,
    }
    score = round(100.0 * weighted_sum(components, POST_TASK_WEIGHTS), 1)
    return QualityRecord(
        task_id=record.task_id,
        success=record.success,
        quality_score=score,
        latency_ms=record.latency_ms,
        retry_count=record.retry_count,
        human_correction=record.edited_within(EDIT_WINDOW_MS),
    )
```

Lines are appended, never rewritten; `metrics/quality.jsonl` is rotated daily alongside the other
metric streams.

## 4. CLI: `metrics report`

`metrics report` prints an aggregate over a trailing window of `metrics/quality.jsonl`.

```
metrics report --window 7d
```

| Flag | Default | Notes |
| --- | --- | --- |
| `--window` | `24h` | Trailing window; accepts `h`, `d`, `w` suffixes |

Output prints four headline figures:

- **success rate** — fraction of records with `success: true`
- **mean quality** — arithmetic mean of `quality_score`
- **p50 / p95 latency** — percentiles of `latency_ms`
- **retry rate** — fraction of records with `retry_count > 0`

```
$ metrics report --window 7d
window:      7d  (2024-05-11 → 202