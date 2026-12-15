# Quality Scoring: `QualityScorer`, `quality_score`, and the `metrics quality` CLI

## 1. Purpose

Success rate is saturated at 100% and carries no signal. A task that reports `success` may still have
taken three times the plausible latency, spent four times the plausible tokens, retried six times, or
returned an artifact that is empty, schema-invalid, or cut off mid-record. The binary
`success`/`failure` flag is **kept unchanged** — it remains the gate — and every task now also emits
**four sub-scores** from a `QualityScorer` that runs alongside the success/failure counter:

- **`latency_z`** — z-score of wall-clock latency against the 30-day p50 (and spread) for the same
  `task_type`
- **`token_cost_z`** — z-score of tokens consumed against the same 30-day distribution
- **`retry_count`** — how many times the task was retried before settling
- **`output_completeness`** — heuristic over three checks: non-empty artifact, schema-valid artifact,
  no truncation markers

These four sub-scores are observability only. They never change a run's `success` verdict and are
never part of the gate. They are surfaced by a new CLI command,
`metrics quality --window 7d --top 20`, which lists the 20 highest-cost, slowest, or most-retried
tasks **even when `success_rate` is 100%**.

> This section supersedes the earlier seven-signal composite (`output_accepted_without_edit` /
> `retries_used` / `human_interventions` / `tokens_per_unit_output` /
> `cost_vs_task_class_median` / `self_check_passed` / `near_duplicate_resubmit`), the earlier
> four-axis composite (`completeness` / `format_conformance` / `tool_error_count` /
> `latency_vs_p50`), the five-component composite (correctness / efficiency / autonomy / artifact
> completeness / confidence), the four-component `output_length_vs_expectation` /
> `tool_call_efficiency` / `self_reported_confidence` / `llm_judge_rubric` blend, the
> `metrics/quality_scores` table, and the `metrics/quality.jsonl` append-only log. Those are not
> implemented; the schema below replaces them.

## 2. `QualityScorer`

`QualityScorer` is a single-pass, side-effect-free evaluator. It never mutates the result or the
trace, never raises on malformed input, and never changes a run's `success` verdict. It returns the
four sub-scores plus a `0–1` composite that is reported alongside them and never gated on.

```python
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

# z-scores are clipped so a single pathological task cannot dominate a window's ranking.
Z_CLIP = 3.0

# Substrings that indicate an artifact was cut off. Case-folded before matching.
TRUNCATION_MARKERS = ("...", "[truncated]", "…", "<cut>", "[cut]", "truncated]")

# Weights for the composite. The composite is informational; the gate is still `success`.
WEIGHTS = {
    "latency_z": 0.30,
    "token_cost_z": 0.25,
    "retry_count": 0.15,
    "output_completeness": 0.30,
}


@dataclass(frozen=True)
class QualitySubScores:
    latency_z: float
    token_cost_z: float
    retry_count: int
    output_completeness: float
    composite: float


def _clip(z: float) -> float:
    return max(-Z_CLIP, min(Z_CLIP, z))


def _completeness(artifact: Any, schema: Mapping[str, Any] | None) -> float:
    """Three checks, one third of the score each: non-empty, schema-valid, untruncated."""
    score = 0.0
    if artifact:
        score += 1 / 3
    if schema is None or _schema_valid(artifact, schema):
        score += 1 / 3
    if not _has_truncation_marker(artifact):
        score += 1 / 3
    return score


def _has_truncation_marker(artifact: Any) -> bool:
    if not isinstance(artifact, str):
        return False
    folded = artifact.casefold()
    return any(marker in folded for marker in TRUNCATION_MARKERS)


class QualityScorer:
    """Evaluates one finished run. Never raises; never touches the gate."""

    def score(self, result: Mapping[str, Any], dist: Mapping[str, Any]) -> QualitySubScores:
        latency_ms = float(result.get("latency_ms") or 0.0)
        tokens = float(result.get("tokens_consumed") or 0.0)
        retries = int(result.get("retry_count") or 0)

        latency_z = _clip(_z(latency_ms, dist.get("latency_p50_ms"), dist.get("latency_mad_ms")))
        token_cost_z = _clip(_z(tokens, dist.get("token_p50"), dist.get("token_mad")))
        completeness = _completeness(result.get("artifact"), result.get("artifact_schema"))

        composite = (
            WEIGHTS["latency_z"] * _normalise_z(latency_z)
            + WEIGHTS["token_cost_z"] * _normalise_z(token_cost_z)
            + WEIGHTS["retry_count"] * _normalise_retries(retries)
            + WEIGHTS["output_completeness"] * completeness
        )

        return QualitySubScores(
            latency_z=round(latency_z, 4),
            token_cost_z=round(token_cost_z, 4),
            retry_count=retries,
            output_completeness=round(completeness, 4),
            composite=round(composite, 4),
        )
```

## 3. Multi-dimensional `quality` score (replaces the binary flag as the reported metric)

The four sub-scores above are per-run and unbounded. The metric that dashboards and reviews actually
read is a single **multi-dimensional quality score**, which replaces the binary `success` flag as the
reported and ranked outcome for a task. `success` is retained only as the gate in the runner's exit
path; it is no longer what the dashboard, the review queue, or the CLI sort on.

```
quality = w1 * output_validated
        + w2 * latency_percentile_score
        + w3 * (1 - normalized_token_cost)
        + w4 * user_acceptance
```

| Term | Range | Definition |
| --- | --- | --- |
| `output_validated` | 0–1 | 1.0 if the artifact is non-empty, schema-valid, and free of truncation markers; otherwise the fraction of those three checks that pass |
| `latency_percentile_score` | 0–1 | `1 - percentile_rank(latency_ms)` within the 30-day distribution for the same `task_type`; 0.5 when the distribution is empty |
| `normalized_token_cost` | 0–1 | `min(1, tokens_consumed / token_budget)` for the task class |
| `user_acceptance` | 0–1 | 1.0 when a human reviewer accepted the artifact without edit, 0.0 when rejected, 0.5 when no review was recorded |

Weights are `w1 = 0.35`, `w2 = 0.25`, `w3 = 0.20`, `w4 = 0.20`. The score is clamped to `[0, 1]` and
rounded to four decimals. Like the sub-scores, it is never part of the gate.

## 4. Quality dimension alongside the binary success flag

The binary flag answers "did it finish?". It does not answer "was finishing it cheap, fast, and
without rework?". This section adds that second dimension as a first-class, persisted metric.

### 4.1 Formula

```
score(task) = 0.4 * outcome
            + 0.2 * retries_avoided
            + 0.2 * (1 - normalized_latency)
            + 0.2 * kb_reuse_bonus
```

| Term | Range | Definition |
| --- | --- | --- |
| `outcome` | 0–1 | 1.0 on `success`,