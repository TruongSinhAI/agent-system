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
    "latency_z