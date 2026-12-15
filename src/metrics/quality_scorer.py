# Quality Scoring: `QualityScorer`, `quality_score`, and the `metrics quality` CLI

## 1. Purpose

Success rate is saturated at 100% and carries no signal. A task that reports `success` may still have
retried six times, spent three times the plausible tokens, skipped its own self-check, or been
immediately re-issued by the user as a near-duplicate. The binary `success`/`failure` flag is
therefore **kept unchanged** — it remains the gate — and every task now also carries a **`quality`
dimension: a score in `0–1`**, computed independently of that flag from a weighted composite over
seven signals:

- **output_accepted_without_edit** — whether the artifact was accepted as-is, with no human edit
- **retries_used** — how many times the task was retried before settling
- **human_interventions** — how many times a human had to steer, correct, or re-prompt mid-task
- **tokens_per_unit_output** — tokens consumed per unit of delivered artifact (lines/bytes/records)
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
    "output_accepted_without_edit": 0.20,
    "retries_used":                 0.15,
    "human_interventions":          0.15,
    "tokens_per_unit_output":       0.20,
    "cost_vs_task_class_median":    0.15,
    "self_check_passed":            0.10,
    "near_duplicate_resubmit":      0.05,
}

RETRY_HALF_LIFE   = 2        # 2 retries => 0.5 on this axis, never negative
COST_TOLERANCE    = 1.5      # up to 1.5x the class median costs nothing
NEAR_DUPLICATE_MS = 5 * 60 * 1000   # 5 minutes
INTERVENTION_HALF_LIFE = 2   # 2 interventions => 0.5 on this axis, never negative
# Tokens per unit of output at which this axis scores 1.0, per task class.
TOKENS_PER_UNIT_BUDGET = {
    "default": 40,
    "codegen": 25,
    "lookup":  60,
}

# Median tokens / median latency (ms) per task class, refreshed nightly from the trace store.
TASK_CLASS_MEDIAN = {
    "default": {"tokens": 4000,  "latency_ms": 20000},
    "codegen": {"tokens": 12000, "latency_ms": 60000},
    "lookup":  {"tokens": 900,   "latency_ms": 4000},
}


def _output_accepted_component(accepted_without_edit: bool | None) -> float:
    """1.0 if the artifact was taken as-is; 0.0 if edited; neutral 0.5 if never reviewed."""
    if accepted_without_edit is None:
        return 0.5
    return 1.0 if accepted_without_edit else 0.0


def _retries_component(retries_used: int) -> float:
    """1.0 at zero retries, halving every RETRY_HALF_LIFE retries, floored at 0."""
    if retries_used <= 0:
        return 1.0
    return max(0.0, 0.5 ** (retries_used / RETRY_HALF_LIFE))


def _interventions_component(human_interventions: int) -> float:
    """1.0 at zero interventions, halving every INTERVENTION_HALF_LIFE, floored at 0."""
    if human_interventions <= 0:
        return 1.0
    return max(0.0, 0.5 ** (human_interventions / INTERVENTION_HALF_LIFE))


def _tokens_per_unit_component(tokens: int, units_out: float, task_class: str) -> float:
    """1.0 at or under the class budget, decaying to 0 at 3x the budget. Zero output => 0.0."""
    if units_out <= 0:
        return 0.0
    budget = TOKENS_PER_UNIT_B