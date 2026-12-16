# Quality Scoring: per-task `quality_log.jsonl`, the composite score, and `metrics/report.py`

## 1. Purpose

Binary success is insufficient signal at 100%. A task that reports `success` may still have returned
an artifact that is complete-looking but missing the one field the caller asked for, or one that
cites a fact that is not in the source. The binary `success`/`failure` flag is **kept unchanged** —
it remains the gate in the runner's exit path — and quality is now a **per-task** measurement
layered on top of it: every task, successful or not, writes exactly one JSON line.

Each line carries the raw observables (latency, retries, token counts, cost, a schema/parse check,
and a verdict) plus a composite score in `[0, 1]` built from four weighted terms. The log is the
single source of truth for `metrics/report.py` and for the dashboard's degradation watch widget.

> This section supersedes the earlier sampled design (`SampledQualityJudge`, `SAMPLE_RATE = 0.05`,
> `should_judge`, `JUDGE_PROMPT`, `_clamp`, `judge_artifact`, the three-axis
> `completeness`/`correctness`/`format_compliance` response, the 7-day rolling mean alert at 0.80)
> and the earlier four-signal composite (`tool_efficiency` / `latency_score` / `token_score` /
> `rubric_score`), the `QualityScorer` class and its `QualityScore` dataclass, the `WEIGHTS` table,
> `REDUNDANT_CALL_PENALTY` / `RETRY_PENALTY` / `LATENCY_SATURATION` constants, the `_ratio_score` /
> `_tool_efficiency` / `_token_score` helpers, and the `metrics/quality.jsonl` log. None of those are
> implemented; the schema below replaces them. Quality is no longer sampled and no longer an LLM call.

## 2. The log

One JSON line per task, appended to `metrics/quality_log.jsonl`. The line is written in the runner's
record path, after the artifact exists and after the schema/parse check has run.

```python
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping

QUALITY_LOG = Path("metrics/quality_log.jsonl")

W_OUTPUT_VALID = 0.4
W_LATENCY_PCT = 0.3
W_RETRY = 0.2
W_COST_PCT = 0.1


@dataclass(frozen=True)
class QualityRecord:
    ts: str                      # ISO-8601 UTC, second precision
    task_id: str
    task_class: str
    success: bool
    latency_ms: float
    retries: int
    tokens_in: int
    tokens_out: int
    est_cost_usd: float
    output_valid: bool           # schema/parse check on the artifact
    human_or_auto_verdict: str   # "human" | "auto"
```

`output_valid` is the only non-latency term that is not derived from counters: it is set by the
existing schema/parse check and is `False` when the artifact cannot be parsed as the requested shape.
`human_or_auto_verdict` records who decided — a human reviewer's verdict when one exists, otherwise
`"auto"`.

## 3. Composite score

```python
def _pct(values: list[float], x: float, lower_is_better: bool = True) -> float:
    """Fraction of `values` that rank worse than `x`. Empty baseline -> neutral 0.5."""
    if not values:
        return 0.5
    if lower_is_better:
        return sum(1 for v in values if v > x) / len(values)
    return sum(1 for v in values if v < x) / len(values)


def _retry_rate(retries: int) -> float:
    """Per-task retry rate in [0, 1]; 0 retries -> 0.0, one retry -> 0.5, and so on."""
    return retries / (retries + 1.0) if retries >= 0 else 1.0


def composite_score(
    output_valid: bool,
    latency_ms: float,
    retries: int,
    est_cost_usd: float,
    latency_baseline: list[float],
    cost_baseline: list[float],
) -> float:
    score = (
        W_OUTPUT_VALID * (1.0 if output_valid else 0.0)
        + W_LATENCY_PCT * _pct(latency_baseline, latency_ms)
        + W_RETRY * (1.0 - _retry_rate(retries))
        + W_COST_PCT * _pct(cost_baseline, est_cost_usd)
    )
    return min(1.0, max(0.0, score))
```

`latency_percentile` and `cost_percentile` are computed against the trailing window's own
distribution, so a fast task on a fast day still ranks well. `latency_percentile` is the fraction of
window tasks that were **slower**; `cost_percentile` is the fraction that were **more expensive**.

## 4. Shadow-evaluation agent

The per-task log is cheap and exhaustive but only measures counters and shape. A second, **shadow**
layer adds judgement: a separate agent samples **10% of completed tasks, stratified by
`task_type`**, and scores each on a 4-axis rubric through one cheap model call. It is shadow — it
never gates the runner's exit path, never writes to `quality_log.jsonl`, and a judge failure is
logged and dropped rather than retried into the record path.

### 4.1 Sampling

Stratification is by `task_type`, so a rare class is not crowded out by a high-volume one. Within
each stratum the draw is a deterministic hash of `task_id` against the 10% threshold, which keeps the
sample reproducible across re-runs and avoids a per-process RNG.

```python
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

SCORES_LOG = Path("knowledge/scores.jsonl")
SHADOW_SAMPLE_RATE = 0.10
RUBRIC_AXES = ("correctness", "completeness", "efficiency", "instruction_following")


@dataclass(frozen=True)
class ShadowScore:
    ts: str
    task_id: str
    task_type: str
    correctness: int          # 1-5
    completeness: int         # 1-5
    efficiency: int           # 1-5
    instruction_following: int  # 1-5
    mean: float               # mean of the four axes, [1, 5]
    judge_model: str
    duration_ms: float
    tokens: int
```

### 4.2 Rubric

Each axis is scored 1-5 by the judge model. `efficiency` is not a free judgement: the judge is given
the task's duration and token count against the **cluster median** for that `task_type`, and scores 5
when both are at or below the median, 1 when both are at or above twice the median, with 2-4 in
between. The other three axes are read off the artifact and the task's instruction text.

```python
def _efficiency_axis(duration_ms: float, tokens: int, median_ms: float, median_tokens: int) -> int:
    """5 at/below cluster median, 1 at/above 2x median on both axes, linear between."""
    def ratio(value: float, median: float) -> float:
        return value / median if median > 0 else 1.0

    r = max(ratio(duration_ms, median_ms), ratio(tokens, median_tokens))
    if r <= 1.0:
        return 5
    if r >= 2.0:
        return 1
    return max(1, min(5, round(5 - 4 * (r - 1.0))))
```

### 4.3 Output

One JSON line per