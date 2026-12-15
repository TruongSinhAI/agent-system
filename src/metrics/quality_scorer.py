# Quality Scoring: `score_task`, `metrics/quality.jsonl`, and `metrics quality`

## 1. Purpose

Success rate is saturated at 100% and carries no signal. A task that reports `success` may still have
delivered half the required deliverables, emitted an artifact that fails its schema, swallowed four
tool errors, or taken three times the median wall clock for its task type. The binary
success/failure flag is therefore **kept unchanged** — it remains the gate — and every task now also
emits a **quality score in `0–100`**, computed independently of that flag from a weighted composite
over four axes:

- **completeness** — fraction of the task's required deliverables actually present in the result
- **format_conformance** — fraction of schema/lint/structure checks the emitted artifact passes
- **tool_error_count** — raw tool errors, decayed
- **latency_vs_p50** — wall clock relative to the rolling `task_type` p50

The score is an observability signal only. It never changes a run's `success` verdict and is never
part of the gate.

> This section supersedes the earlier five-observable composite (`latency_z` / `token_z` /
> `retry_count` / `human_edit_distance` / `user_rating`), the five-component composite
> (correctness / efficiency / autonomy / artifact completeness / confidence), the four-component
> `retries_used` / `tokens_consumed` / `wall_clock` / `knowledge_hits_used` blend, the
> `metrics/quality_scores` table, and the `output_non_empty` / `schema_valid` /
> `latency_within_p95` / `no_retries` / `no_user_edit` blend. Those are not implemented; the schema
> below replaces them.

## 2. `score_task(result, task)`

`score_task` is a single-pass, side-effect-free function. It never mutates the result or the trace,
never raises on malformed input, and never changes a run's `success` verdict. It returns a single
`0–100` float.

```python
WEIGHTS = {
    "completeness":         0.35,
    "format_conformance":   0.25,
    "tool_error_count":     0.20,
    "latency_vs_p50":       0.20,
}

ERROR_DECAY = 0.5     # 0 errors -> 1.0, 1 -> 0.5, 2 -> 0.25, 3 -> 0.125
P50_FLOOR   = 0.25    # a very slow task scores 0.25 on this axis, never negative

def _latency_component(wall_clock_ms: float, p50_ms: float) -> float:
    """1.0 at p50, decaying to P50_FLOOR at 5x p50. A missing distribution is neutral."""
    if p50_ms <= 0:
        return 1.0
    ratio = wall_clock_ms / p50_ms
    return max(P50_FLOOR, min(1.0, 1.0 - (ratio - 1.0) * 0.25))

def score_task(result: TaskResult, task: TaskSpec) -> float:
    completeness       = _completeness(result, task)        # 0-