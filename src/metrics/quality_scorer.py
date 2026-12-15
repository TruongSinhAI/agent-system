# Quality Scoring: `QualityScorer`, `quality_score`, and the `metrics quality` CLI

## 1. Purpose

Success rate is saturated at 100% and carries no signal. A task that reports `success` may still have
retried six times, spent three times the plausible tokens, skipped its own self-check, or been
immediately re-issued by the user as a near-duplicate. The binary `success`/`failure` flag is
therefore **kept unchanged** — it remains the gate — and every task now also carries a **`quality`
dimension: a score in `0–1`**, computed independently of that flag from a weighted composite over
four signals:

- **retries_used** — how many times the task was retried before settling
- **cost_vs_task_class_median** — tokens and wall-clock latency relative to the task class's median
- **self_check_passed** — whether the output passed a cheap self-check (schema/length/empty-artifact)
- **near_duplicate_resubmit** — whether the user re-issued a near-duplicate request within 5 minutes

The score is an observability signal only. It never changes a run's `success` verdict and is never
part of the gate.

> This section supersedes the earlier four-axis composite (`completeness` / `format_conformance` /
> `tool_error_count` / `latency_vs_p50`), the earlier five-observable composite (`latency_z` /
> `token_z` / `retry_count` / `human_edit_distance` / `user_rating`), the five-component composite
> (correctness / efficiency / autonomy / artifact completeness / confidence), the four-component
> `output_length_vs_expectation` / `tool_call_efficiency` / `self_reported_confidence` /
> `llm_judge_rubric` blend, the `metrics/quality_scores` table, the `metrics/quality.jsonl`
> append-only log, and the `output_non_empty` / `schema_valid` / `latency_within_p95` / `no_retries`
> / `no_user_edit` blend. Those are not implemented; the schema below replaces them.

## 2. `QualityScorer`

`QualityScorer` is a single-pass, side-effect-free evaluator. It never mutates the result or the
trace, never raises on malformed input, and never changes a run's `success` verdict. It returns a
single `0–1` float.

```python
WEIGHTS = {
    "retries_used":              0.25,
    "cost_vs_task_class_median": 0.30,
    "self_check_passed":         0.25,
    "near_duplicate_resubmit":   0.20,
}

RETRY_HALF_LIFE   = 2        # 2 retries => 0.5 on this axis, never negative
COST_TOLERANCE    = 1.5      # up to 1.5x the class median costs nothing
NEAR_DUPLICATE_MS = 5 * 60 * 1000   # 5 minutes

# Median tokens / median latency (ms) per task class, refreshed nightly from the trace store.
TASK_CLASS_MEDIAN = {
    "default": {"tokens": 4000,  "latency_ms": 20000},
    "codegen": {"tokens": 12000, "latency_ms": 60000},
    "lookup":  {"tokens": 900,   "latency_ms": 4000},
}


def _retries_component(retries_used: int) -> float:
    """1.0 at zero retries, halving every RETRY_HALF_LIFE retries, floored at 0."""
    if retries_used <= 0:
        return 1.0
    return max(0.0, 0.5 ** (retries_used / RETRY_HALF_LIFE))


def _cost_component(tokens: int, latency_ms: int, task_class: str) -> float:
    """1.0 at or below COST_TOLERANCE x the class median, decaying toward 0 at 3x it."""
    med = TASK_CLASS_MEDIAN.get(task_class, TASK_CLASS_MEDIAN["default"])
    ratios = [tokens / med["tokens"], latency_ms / med["latency_ms"]] if med["tokens"] else [1.0]
    worst = max(ratios)
    if worst <= COST_TOLERANCE:
        return 1.0
    return max(0.0, 1.0 - (worst - COST_TOLERANCE) / (3.0 - COST_TOLERANCE))


def _self_check_component(check_passed: bool | None) -> float:
    """Binary: the cheap self-check either ran and passed, or it did not."""
    return 1.0 if check_passed else 0.0


def _duplicate_component(resubmitted_within_5min: bool) -> float:
    """1.0 when the user did not re-issue, 0.0 when they did within the window."""
    return 0.0 if resubmitted_within_5min else 1.0


class QualityScorer:
    def __init__(self, medians: dict | None = None):
        self._medians = medians or TASK_CLASS_MEDIAN

    def scored(self, result: TaskResult, task: TaskSpec) -> tuple[float, dict]:
        med = self._medians.get(task.task_class, self._medians["default"])
        components = {
            "retries_used": _retries_component(result.retries_used),
            "cost_vs_task_class_median": _cost_component(
                result.tokens_consumed, result.latency_ms, task.task_class),
            "self_check_passed": _self_check_component(result.self_check_passed),
            "near_duplicate_resubmit": _duplicate_component(
                result.resubmitted_within(NEAR_DUPLICATE_MS)),
        }
        total_w = sum(WEIGHTS[k] for k in components)
        score = sum(WEIGHTS[k] * v for k, v in components.items()) / total_w
        return round(score, 4), {"components": components, "task_class": task.task_class}
```

`scored` is the only entry point; `score_task(result, task)` remains as a thin wrapper returning just
the float for call sites that do not need the component breakdown.

## 3. Persistence: `quality_score` on the task record

The score is written once, at task completion, as a first-class field on the task record — there is no
separate append-only log to reconcile.

```jsonc
{
  "task_id": "t_

## 4. Multi-dimensional scoring layer: `score_trace`

`success` is no longer the whole story. On