# Post-Task Quality Scoring: `score_task(task_output, rubric)`, `quality_score` Emission & `--quality-floor 70` Degraded Routing

## 1. Purpose

Success rate is saturated at 100% and no longer discriminates between tasks. A task that reports
`success` may still have failed its own self-check, emitted a malformed payload, needed four
rework rounds, or drifted from the rubric. This change adds a **post-task quality scoring layer**
built around a single pure function — `score_task(task_output, rubric)` — that returns a **0–100
quality score from four weighted signals**, wires that score into the task completion hook so every
run emits `quality_score` alongside `success: true`, and introduces `--quality-floor 70` in the task
runner config so that sub-floor runs are logged as `degraded` and routed to the trace collector for
review.

```
quality_score = 0.20 * verifier_pass
              + 0.25 * schema_conformance
              + 0.25 * rework_score
              + 0.30 * llm_judge
```

## 2. `score_task`

`score_task` is a single-pass, side-effect-free module. It never mutates task state, never raises on
malformed input, and never changes a run's `success` verdict.

```python
def score_task(task_output: TaskOutput, rubric: Rubric) -> QualityScore: ...

@dataclass(frozen=True)
class QualityScore:
    quality_score: float          # 0.0–100.0, one decimal place
    signals: dict[str, Signal]    # per-signal raw value, weighted value, source
    weights: dict[str, float]     # weights actually applied
    degraded: bool                # quality_score < floor
```

Scoring is non-blocking and best-effort: any signal that cannot be evaluated falls back to its
neutral score (`50`) and is tagged with an explicit `*_source` field so the composite remains
recomputable and auditable. All four signals are computed on a **0–100** scale; no rescaling is
applied before weighting.

### 2.1 Signal 1 — `verifier_pass` (weight `0.20`)

The verifier / self-check boolean already recorded on the task output.

| Condition | Score | `verifier_source` |
| --- | --- | --- |
| Self-check ran and passed | `100` | `verifier` |
| Self-check ran and failed | `0` | `verifier` |
| No verifier configured, or verifier errored | `50` | `unavailable` |

A skipped verifier is **not** treated as a pass. Neutral `50` keeps the run mid-range rather than
penalising tasks that were never instrumented.

### 2.2 Signal 2 — `schema_conformance` (weight `0.25`)

The output is validated against the task's declared output schema.

| Condition | Score | `schema_source` |
| --- | --- | --- |
| Full conformance: all required keys, correct types, no extra top-level keys | `100` | `schema` |
| All required keys present, ≤2 recoverable violations (coercible types, extra keys) | `max(0, 100 - 15 * violations)` | `schema` |
| Required keys missing, or root type mismatch | `0` | `schema` |
| No schema declared for the task type | `50` | `unavailable` |

Missing required keys are a hard zero — partial credit exists only for *recoverable* shape drift.

### 2.3 Signal 3 — `rework_score` (weight `0.25`)

Retry-or-rework count, where `0` is best. Each rework round costs 25 points.

| Rework count | Score |
| --- | --- |
| `0` | `100` |
| `1` | `75` |
| `2` | `50` |
| `3` | `25` |
| `>= 4` | `0` |

```python
rework_score = max(0.0, 100.0 - 25.0 * rework_count)
```

Rework counts include verifier-triggered retries and human/agent re-prompt rounds; it excludes
transient transport retries that produced no new output artefact.

### 2.4 Signal 4 — `llm_judge` (weight `0.30`)

An LLM-as-judge call scores the output against the rubric. The judge prompt is fixed at five lines
so that judge runs stay cheap, cacheable and diffable:

```
You are grading one task output against one rubric.
Rubric: {rubric.criteria}
Output: {task_output.text}
Score 0-100 for how completely and correctly the output satisfies the rubric.
Reply with JSON only: {"score": <int 0-100>, "reason": "<one sentence>"}.
```

| Condition | Score | `judge_source` |
| --- | --- | --- |
| Judge returned a parseable score | `clamp(score, 0, 100)` | `judge` |
| No rubric declared, judge disabled, judge timeout, or unparseable reply | `50` | `unavailable` |

Judge failures are logged but never fail the run. Judge calls are opt-in per rubric and are skipped
entirely when `rework_count >= 4`, since the rework signal already pins the composite near the floor.

## 3. Composite

```python
weights = {"verifier_pass": 0.20, "schema_con