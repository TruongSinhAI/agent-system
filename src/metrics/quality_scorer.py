# Quality Scoring: `SampledQualityJudge`, `quality_log.jsonl`, and the daily `quality` field

## 1. Purpose

Success rate is binary and currently reads 100.0%, which is uninformative. A task that reports
`success` may still have returned an artifact that is complete-looking but missing the one field the
caller asked for, or one that cites a fact that is not in the source. The binary `success`/`failure`
flag is **kept unchanged** — it remains the gate in the runner's exit path — and quality is now a
**post-hoc, sampled** measurement layered on top of it.

Quality is computed by an LLM judge on a **5% random sample of successful tasks only**. Failed tasks
are not judged: they are already accounted for by `success_rate`, and judging them would double-count
the failure signal. Each judged task is scored on three independent axes:

- **`completeness`** — is every field the caller asked for present and populated (0–1)
- **`correctness`** — are the cited facts correct against the source material (0–1)
- **`format_compliance`** — does the artifact match the requested shape/schema (0–1)

The per-task `quality` value is the unweighted mean of those three axes. Judged results are appended
to `metrics/quality_log.jsonl`. The daily summary gains a `quality` field alongside `success_rate`,
and an alert fires when the **7-day rolling mean** of `quality` drops below **0.80**.

> This section supersedes the earlier four-signal weighted composite (`tool_efficiency` /
> `latency_score` / `token_score` / `rubric_score`), the `QualityScorer` class and its
> `QualityScore` dataclass, the `WEIGHTS` table, `REDUNDANT_CALL_PENALTY` / `RETRY_PENALTY` /
> `LATENCY_SATURATION` constants, the `_ratio_score` / `_tool_efficiency` / `_token_score` helpers,
> and the `metrics/quality.jsonl` log. Those are not implemented; the schema below replaces them.
> Quality is no longer computed inline on every run and is no longer a weighted blend.

## 2. Sampling

Sampling happens at the point where a run is recorded, not inside the judge. Only runs whose
`success` verdict is true are eligible.

```python
from __future__ import annotations

import random
from typing import Any, Mapping

# Fraction of successful tasks that get judged. Deterministic per task_id so that
# a replay of the same run lands in (or out of) the sample identically.
SAMPLE_RATE = 0.05


def should_judge(result: Mapping[str, Any], rng: random.Random | None = None) -> bool:
    """True if this successful run is in the quality sample. Failed runs are never judged."""
    if not result.get("success"):
        return False
    r = rng if rng is not None else random
    return r.random() < SAMPLE_RATE
```

The sample is drawn per run, not per day, so the daily `quality` mean is over whatever subset of that
day's successes happened to be drawn. On a day with very few successes the sample may be empty; in
that case the day's `quality` is `null` and the rolling mean skips it rather than treating it as 0.

## 3. The judge

The judge is a single LLM call per sampled task. It returns three axes in one structured response;
it never returns a single blended number, so a regression on one axis is visible on its own.

```python
JUDGE_PROMPT = """You are grading one finished task artifact. Score three axes independently.

completeness: 1.0 if every field the caller asked for is present and populated.
              0.5 if the artifact is present but omits or leaves blank one requested field.
              0.0 if the artifact is empty, cut off mid-record, or answers a different question.

correctness:  1.0 if every cited fact matches the source material.
              0.5 if at least one cited fact is wrong or unsupported.
              0.0 if the artifact cites no checkable facts, or most are wrong.

format_compliance: 1.0 if the artifact matches the requested shape/schema exactly.
                   0.5 if it is structurally usable but deviates in field naming, ordering, or units.
                   0.0 if it cannot be parsed as the requested shape.

Return JSON: {"completeness": float, "correctness": float, "format_compliance": float}
All values in [0, 1]. Do not return a total."""


def _clamp(x: Any) -> float:
    try:
        return min(1.0, max(0.0, float(x)))
    except (TypeError, ValueError):
        return 0.0


def judge_artifact(judge: Any, result: Mapping[str, Any]) -> dict[str, float]:
    """One LLM call. Never raises; a judge failure yields all-zero axes, not a skipped row."""
    try:
        raw = judge(JUDGE_PROMPT, result.get("artifact"))
    except Exception:
        return {"completeness": 0.0, "correctness": 0.0, "format_compliance": 0.0}
    return {
        "completeness": _clamp(raw.get("completeness")),
        "correctness": _clamp(raw.get("correctness")),
        "format_compliance": _clamp(raw.get("format_compliance")),
    }


def quality_of(axes: Mapping[str, float]) -> float:
    """Unweighted mean of the three axes. No weighting: we have no evidence to prefer one."""
    return round(sum(axes.values()) / len(axes), 4)
```

A judge exception is recorded as a scored row with all axes at 0.0 and an `error` key, not as a
missing row. Dropping the row would silently bias the rolling mean upward, since judge failures
cluster on large artifacts.

## 4. Persistence: `metrics/quality_log.jsonl`

One JSON line per judged task. Append-only; nothing rewrites it in place.

```python
import json
import os
from datetime import datetime, timezone

QUALITY_LOG = "metrics/quality_log.jsonl"


def append_quality_row(result: Mapping[str, Any], axes: Mapping[str, float], error: str | None = None) -> None:
    os.makedirs(os.path.dirname(QUALITY_LOG), exist_ok=True)
    row = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "task_id": result.get("task_id"),
        "task_type": result.get("task_type"),
        "completeness": axes["completeness"],
        "correctness": axes["correctness"],
        "format_compliance": axes["format_compliance"],
        "quality": quality_of(axes),
    }
    if error:
        row["error"] = error
    with open(QUALITY_LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")
```

The file is not read back for the daily summary; the summary reads it once per day and aggregates.

## 5. Daily summary and the 7-day alert

The daily summary gains `quality` next to `success_rate`. `success_rate` is over all runs;
`quality` is over the sampled judged subset only, and is `null` when the subset is empty.

```python
QUALITY_ALERT_THRESHOLD = 0.80
ROLLING_WINDOW_DAYS = 7


def rolling_mean_quality(rows: list[dict], as_of: str) -> float | None:
    """Mean of `quality` over the trailing 7 calendar days. None if no rows in window."""
    window = [r for r in rows if _in_window(r["