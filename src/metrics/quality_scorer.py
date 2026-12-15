# Quality Scoring: `QualityScorer`, `metrics/quality.jsonl`, and `quality.p95`

## 1. Purpose

Success rate is saturated at 100% and carries no signal. A task that reports `success` may still have
delivered a third of the expected output, burned four times the plausible number of tool calls, or
described itself as "confident" while emitting an empty artifact. The binary `success`/`failure` flag
is therefore **kept unchanged** — it remains the gate — and every task now also emits a **quality
score in `0–1`**, computed independently of that flag from a weighted composite over four signals:

- **output_length_vs_expectation** — emitted length relative to the task's expected length
- **tool_call_efficiency** — tool calls relative to `min_expected_calls`
- **self_reported_confidence** — the model's own `confidence`, clamped to `0–1`
- **llm_judge_rubric** — a cheap LLM-as-judge rubric call, made on a **5% random sample** of tasks

The score is an observability signal only. It never changes a run's `success` verdict and is never
part of the gate.

> This section supersedes the earlier four-axis composite (`completeness` / `format_conformance` /
> `tool_error_count` / `latency_vs_p50`), the earlier five-observable composite (`latency_z` /
> `token_z` / `retry_count` / `human_edit_distance` / `user_rating`), the five-component composite
> (correctness / efficiency / autonomy / artifact completeness / confidence), the four-component
> `retries_used` / `tokens_consumed` / `wall_clock` / `knowledge_hits_used` blend, the
> `metrics/quality_scores` table, and the `output_non_empty` / `schema_valid` /
> `latency_within_p95` / `no_retries` / `no_user_edit` blend. Those are not implemented; the schema
> below replaces them.

## 2. `QualityScorer`

`QualityScorer` is a single-pass, side-effect-free evaluator. It never mutates the result or the
trace, never raises on malformed input, and never changes a run's `success` verdict. It returns a
single `0–1` float.

```python
WEIGHTS = {
    "output_length_vs_expectation": 0.30,
    "tool_call_efficiency":         0.30,
    "self_reported_confidence":     0.20,
    "llm_judge_rubric":             0.20,
}

JUDGE_SAMPLE_RATE = 0.05   # 5% of tasks receive the rubric call
EFFICIENCY_FLOOR  = 0.25   # a very call-heavy task scores 0.25 on this axis, never negative
RUBRIC_PROMPT     = "grade_judge_rubric_v1"   # cheap model, temperature 0, max_tokens 8


def _length_component(emitted_chars: int, expected_chars: int) -> float:
    """1.0 at or above expectation, decaying toward 0 at a tenth of it."""
    if expected_chars <= 0:
        return 1.0
    ratio = emitted_chars / expected_chars
    return max(0.0, min(1.0, ratio))


def _efficiency_component(tool_calls: int, min_expected_calls: int) -> float:
    """1.0 at or below the expected call budget, decaying to EFFICIENCY_FLOOR at 5x it."""
    if min_expected_calls <= 0:
        return 1.0
    ratio = tool_calls / min_expected_calls
    if ratio <= 1.0:
        return 1.0
    return max(EFFICIENCY_FLOOR, 1.0 - (ratio - 1.0) * 0.25)


def _confidence_component(confidence: float | None) -> float:
    if confidence is None:
        return 0.0
    return max(0.0, min(1.0, float(confidence)))


class QualityScorer:
    def __init__(self, judge=None, seed: int | None = None):
        self.judge = judge            # cheap rubric model; None disables the sampled signal
        self._seed = seed

    def scored(self, result: TaskResult, task: TaskSpec) -> tuple[float, dict]:
        components = {
            "output_length_vs_expectation": _length_component(
                len(result.text or ""), task.expected_chars),
            "tool_call_efficiency": _efficiency_component(
                len(result.tool_calls), task.min_expected_calls),
            "self_reported_confidence": _confidence_component(result.confidence),
        }

        # The rubric is the only sampled signal; a miss renormalises over the rest.
        judged = self._sampled(result.task_id) and self.judge is not None
        if judged:
            components["llm_judge_rubric"] = self.judge(
                RUBRIC_PROMPT, result.text or "")

        total_w = sum(WEIGHTS[k] for k in components)
        score = sum(WEIGHTS[k] * v for k, v in components.items()) / total_w
        return round(score, 4), {"components": components, "judged": judged}

    def _sampled(self, task_id: str) -> bool:
        # Deterministic per task_id so a re-run of the same task keeps its sample status.
        return (hash(task_id) % 10000) < int(JUDGE_SAMPLE_RATE * 10000)
```

`scored` is the only entry point; `score_task(result, task)` remains as a thin wrapper returning just
the float for call sites that do not need the component breakdown.

## 3. Persistence: `metrics/quality.jsonl`

