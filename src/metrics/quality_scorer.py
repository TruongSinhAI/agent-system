# Post-Task Quality Scoring (0–100 Composite), `QualityScorer`, `scores.jsonl` Persistence & `metrics quality` Report

## 1. Purpose

Success rate is saturated at 100% and no longer discriminates between tasks. A task that reports
`success` may still have dropped required content from its spec, needed six self-correction
rounds, been rewritten by a human seconds later, or burned 10× the tokens of its peers. This change
adds a **post-task quality scoring layer** — the `QualityScorer` module — that runs after every
task completes, stamps a **`score` field on every task record**, and exposes the results through a
new CLI command.

```
score = 0.35 * completeness
      + 0.20 * self_correction
      + 0.25 * human_edit_distance
      + 0.20 * token_efficiency
```

## 2. `QualityScorer`

`QualityScorer` is a single-pass, side-effect-free module:

```python
class QualityScorer:
    def score(self, record: TaskRecord) -> ScoredRecord: ...
    def aggregate(self, records: Sequence[ScoredRecord],
                  window: timedelta,
                  group_by: Literal["task_type", "task_signature"]) -> QualityReport: ...
```

It is non-blocking: scoring never mutates a task's `status` and never fails a run. Any component
that cannot be evaluated falls back to its neutral score (`50`) and is tagged with an explicit
`*_source` field so the composite remains recomputable.

All four components are computed on a **0–100** scale; no rescaling is applied at aggregation time.

### 2.1 `completeness` — weight `0.35`

Output completeness is measured against the keywords declared in the task spec
(`task_spec.required_keywords`, matched after case folding, punctuation stripping and stemming).

| Condition | Score | `completeness_source` |
| --- | --- | --- |
| Every required keyword present | `100` | `exact` |
| Present via declared synonym / stem | `100` | `synonym` |
| Fraction of required keywords