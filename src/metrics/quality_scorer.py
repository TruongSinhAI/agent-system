# Quality Scoring: `QualityScorer`, `quality_score`, and the `metrics quality` CLI

## 1. Purpose

Success rate is binary and currently reads 100.0%, which is uninformative. A task that reports
`success` may still have hammered the tool layer with redundant calls, taken three times the
plausible latency, blown its token budget, or returned an artifact that is complete-looking but
missing the one field the caller asked for. The binary `success`/`failure` flag is **kept unchanged**
— it remains the gate in the runner's exit path — and every task now also emits a single
**`quality_score` in `0–1`** from a `QualityScorer` that runs alongside the success/failure counter:

- **`tool_efficiency`** — tool-call efficiency: retries and redundant calls penalised
- **`latency_score`** — latency against the rolling p50 for that `task_type`
- **`token_score`** — token cost against the task's declared budget
- **`rubric_score`** — an LLM-as-judge rubric on output completeness

`quality_score` is the weighted blend of those four, clipped to `[0, 1]`. It is observability only:
it never changes a run's `success` verdict and is never part of the gate. It is appended to
`metrics/quality.jsonl`, and a new dashboard widget shows success rate alongside mean quality score,
p95 latency, and cost per task, each with a 7-day trend sparkline.

> This section supersedes the earlier seven-signal composite (`output_accepted_without_edit` /
> `retries_used` / `human_interventions` / `tokens_per_unit_output` /
> `cost_vs_task_class_median` / `self_check_passed` / `near_duplicate_resubmit`), the earlier
> four-axis composite (`completeness` / `format_conformance` / `tool_error_count` /
> `latency_vs_p50`), the five-component composite (correctness / efficiency / autonomy / artifact
> completeness / confidence), the four-sub-score z-score design (`latency_z` / `token_cost_z` /
> `retry_count` / `output_completeness`), the `metrics/quality_scores` table, and the earlier
> `metrics quality --window 7d --top 20` ranking command. Those are not implemented; the schema
> below replaces them.

## 2. `QualityScorer`

`QualityScorer` is a single-pass, side-effect-free evaluator. It never mutates the result or the
trace, never raises on malformed input, and never changes a run's `success` verdict. It returns the
four signal scores plus the blended `quality_score`.

```python
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

# Weights for the composite. The composite is informational; the gate is still `success`.
WEIGHTS = {
    "tool_efficiency": 0.30,
    "latency_score": 0.25,
    "token_score": 0.25,
    "rubric_score": 0.20,
}

# A redundant call is a repeat of an identical (tool, args-hash) pair already seen in this run.
REDUNDANT_CALL_PENALTY = 0.10
RETRY_PENALTY = 0.15

# Latency at or below the rolling p50 scores 1.0; at 3x p50 it scores 0.0.
LATENCY_SATURATION = 3.0


@dataclass(frozen=True)
class QualityScore:
    tool_efficiency: float
    latency_score: float
    token_score: float
    rubric_score: float
    quality_score: float


def _ratio_score(value: float, baseline: float, saturation: float) -> float:
    """1.0 at or below `baseline`, decaying linearly to 0.0 at `saturation * baseline`."""
    if baseline <= 0:
        return 1.0
    ratio = value / baseline
    if ratio <= 1.0:
        return 1.0
    return max(0.0, 1.0 - (ratio - 1.0) / (saturation - 1.0))


def _tool_efficiency(tool_calls: int, retries: int, redundant_calls: int) -> float:
    """Start at 1.0 and penalise retries and redundant calls; floor at 0.0."""
    score = 1.0
    score -= RETRY_PENALTY * max(0, retries)
    score -= REDUNDANT_CALL_PENALTY * max(0, redundant_calls)
    if tool_calls <= 0:
        # No tool calls is not a failure of efficiency, but it is not a clean 1.0 either.
        score = min(score, 0.9)
    return max(0.0, score)


def _token_score(tokens: float, budget: float) -> float:
    """1.0 at or under budget, decaying to 0.0 at 2x budget."""
    return _ratio_score(tokens, budget, saturation=2.0)


class QualityScorer:
    """Evaluates one finished run. Never raises; never touches the gate."""

    def __init__(self, judge: Any | None = None) -> None:
        # `judge` is any callable(rubric_prompt, artifact) -> float in [0, 1].
        self._judge = judge

    def score(self, result: Mapping[str, Any], dist: Mapping[str, Any]) -> QualityScore:
        tool_calls = int(result.get("tool_calls") or 0)
        retries = int(result.get("retry_count") or 0)
        redundant = int(result.get("redundant_calls") or 0)
        latency_ms = float(result.get("latency_ms") or 0.0)
        tokens = float(result.get("tokens_consumed") or 0.0)
        budget = float(result.get("token_budget") or 0.0)

        tool_efficiency = _tool_efficiency(tool_calls, retries, redundant)
        latency_score = _ratio_score(
            latency_ms, float(dist.get("latency_p50_ms") or 0.0), LATENCY_SATURATION
        )
        token_score = _token_score(tokens, budget)
        rubric_score = self._rubric(result)

        quality = (
            WEIGHTS["tool_efficiency"] * tool_efficiency
            + WEIGHTS["latency_score"] * latency_score
            + WEIGHTS["token_score"] * token_score
            + WEIGHTS["rubric_score"] * rubric_score
        )

        return QualityScore(
            tool_efficiency=round(tool_efficiency, 4),
            latency_score=round(latency_score, 4),
            token_score=round(token_score, 4),
            rubric_score=round(rubric_score, 4),
            quality_score=round(min(1.0, max(0.0, quality)), 4),
        )

    def _rubric(self, result: Mapping[str, Any]) -> float:
        """LLM-as-judge on output completeness. Falls back to 0.5 when no judge is wired."""
        if self._judge is None:
            return 0.5
        try:
            raw = float(self._judge(RUBRIC_PROMPT, result.get("artifact")))
        except Exception:
            return 0.5
        return min(1.0, max(0.0, raw))


RUBRIC_PROMPT = """Judge the artifact on output completeness only.
Score 1.0 if every field the caller asked for is present and populated.
Score 0.5 if the artifact is present but omits or leaves blank one requested field.
Score 0.0 if the artifact is empty, cut off mid-record, or answers a different question.
Return a single number in [0, 1]."""
```

## 3. Persistence: `metrics/quality.jsonl`

Every finished run appends one JSON line. The file is append-only; nothing rewrites it in place.

```python
import json
import os
from datetime import datetime, timezone

QUALITY_LOG = "metrics