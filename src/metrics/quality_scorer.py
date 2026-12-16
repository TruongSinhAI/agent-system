# Quality Scoring: per-task 0-5 quality score in `data/metrics/quality.jsonl`

## 1. Purpose

The binary `success`/`failure` flag is no longer the only per-task outcome. It stays as the runner's
exit gate, but it is now reported **alongside** a graded quality score in `[0, 5]` computed from four
signals:

1. **retry count** for the task,
2. **output validation checks passed** (schema/parse/contract checks),
3. **human/agent correction events** applied to the artifact,
4. **tokens or steps used relative to the median** for that `task_type`.

The score is persisted per task in `data/metrics/quality.jsonl`, surfaced in the daily report next to
success rate, and any task scoring `<= 2` is flagged a **near-miss** and routed to the knowledge
capture queue even though it did not fail.

> This section supersedes the earlier designs in this file: the sampled `SampledQualityJudge`
> (`SAMPLE_RATE = 0.05`, `should_judge`, `JUDGE_PROMPT`, `_clamp`, `judge_artifact`, the three-axis
> `completeness`/`correctness`/`format_compliance` response, the 7-day rolling mean alert at 0.80),
> the four-signal `QualityScorer` / `QualityScore` / `WEIGHTS` / `REDUNDANT_CALL_PENALTY` /
> `RETRY_PENALTY` / `LATENCY_SATURATION` composite over `metrics/quality.jsonl`, the per-task
> `metrics/quality_log.jsonl` record with its `composite_score` in `[0, 1]` (`W_OUTPUT_VALID` /
> `W_LATENCY_PCT` / `W_RETRY` / `W_COST_PCT`, `_pct`, `_retry_rate`), and the shadow-evaluation agent
> (`SCORES_LOG = knowledge/scores.jsonl`, `SHADOW_SAMPLE_RATE = 0.10`, `RUBRIC_AXES`, `ShadowScore`,
> `_efficiency_axis`). None of those are implemented; the schema below replaces them. There is no
> sampling, no LLM judge call, and no separate shadow log.

## 2. The record

One JSON line per task, appended to `data/metrics/quality.jsonl`. The line is written in the runner's
record path, after the artifact exists and after the validation and correction counters are final.

```python
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

QUALITY_LOG = Path("data/metrics/quality.jsonl")

NEAR_MISS_THRESHOLD = 2.0
KNOWLEDGE_QUEUE = Path("knowledge/capture_queue.jsonl")

W_RETRY = 0.25
W_VALIDATION = 0.30
W_CORRECTIONS = 0.25
W_EFFICIENCY = 0.20


@dataclass(frozen=True)
class QualityRecord:
    ts: str                 # ISO-8601 UTC, second precision
    task_id: str
    task_type: str
    success: bool           # unchanged binary gate
    retries: int
    checks_passed: int
    checks_total: int
    corrections: int        # human or agent correction events
    tokens_used: int
    steps_used: int
    quality_score: float    # [0, 5]
    near_miss: bool         # quality_score <= NEAR_MISS_THRESHOLD
```

`checks_passed` / `checks_total` come from the existing validation suite; `corrections` counts every
human or agent edit applied to the artifact after first write; `tokens_used` and `steps_used` are the
raw counters used for the median-relative signal.

## 3. The four signals

Each signal maps to `0-5` independently, then the four are combined by weight.

```python
def retry_signal(retries: int) -> float:
    """5 at zero retries, one point per retry, floored at 0."""
    return max(0.0, min(5.0, 5.0 - float(retries)))


def validation_signal(checks_passed: int, checks_total: int) -> float:
    """Fraction of validation checks passed, scaled to 0-5."""
    if checks_total <= 0:
        return 2.5  # neutral: nothing to check
    return 5.0 * (checks_passed / checks_total)


def correction_signal(corrections: int) -> float:
    """5 at no corrections, one point per correction event, floored at 0."""
    return max(0.0, min(5.0, 5.0 - float(corrections)))


def efficiency_signal(used: float, median: float) -> float:
    """5 at/below the task_type median, 1 at/above 2x median, linear between."""
    if median <= 0:
        return 2.5  # neutral: no baseline yet
    r = used / median
    if r <= 1.0:
        return 5.0
    if r >= 2.0:
        return 1.0
    return max(0.0, min(5.0, 5.0 - 4.0 * (r - 1.0)))
```

The efficiency median is the trailing median of `tokens_used` (or `steps_used`, whichever the task
class reports) over the last 200 tasks **of the same `task_type`**, so a heavy class is not compared
against a light one.

## 4. Composite score

```python
def quality_score(
    retries: int,
    checks_passed: int,
    checks_total: int,
    corrections: int,
    tokens_used: int,
    steps_used: int,
    median_tokens: float,
    median_steps: float,
) -> float:
    score = (
        W_RETRY * retry_signal(retries)
        + W_VALIDATION *