# Quality Scoring: per-task 0-100 quality score in `metrics/quality.jsonl`

## 1. Purpose

Binary `success`/`failure` is uninformative at 100%: every task passes the runner's exit gate, so the
flag carries no signal about artifact quality. It is retained as one input to a graded quality score
in `[0, 100]` computed from four weighted signals:

1. **verification signal** — did a downstream validator/assertion pass for the task's artifact (**40**),
2. **retry signal** — `retry_count == 0` (**20**),
3. **latency signal** — observed latency within the **p90** for that `task_type` (**20**),
4. **cost signal** — `token_cost` within **1.5x** the median `token_cost` for that `task_type` (**20**).

Scores are persisted per task in `metrics/quality.jsonl` (JSON Lines) and the **daily mean** is
surfaced through `metrics quality --daily`.

The success definition in `src/agents/runner.py` changes from a binary exit-code check to
`exit_code == 0 AND quality_score >= 60`; a task that exits cleanly but scores below the threshold is
recorded as a **quality failure** and remains an exit-gate failure otherwise.

> This section supersedes the earlier designs in this file: the per-task `[0, 5]` score in
> `data/metrics/quality.jsonl` (`QUALITY_LOG`, `NEAR_MISS_THRESHOLD = 2.0`, `KNOWLEDGE_QUEUE`,
> `W_RETRY = 0.25` / `W_VALIDATION = 0.30` / `W_CORRECTIONS = 0.25` / `W_EFFICIENCY = 0.20`,
> `retry_signal` / `validation_signal` / `correction_signal` / `efficiency_signal`, the trailing
> 200-task median baseline, and the `<= 2` near-miss routing), the sampled `SampledQualityJudge`
> (`SAMPLE_RATE = 0.05`, `should_judge`, `JUDGE_PROMPT`, `_clamp`, `judge_artifact`, the three-axis
> `completeness`/`correctness`/`format_compliance` response, the 7-day rolling mean alert at 0.80),
> the four-signal `QualityScorer` / `QualityScore` / `WEIGHTS` / `REDUNDANT_CALL_PENALTY` /
> `RETRY_PENALTY` / `LATENCY_SATURATION` composite over `metrics/quality.jsonl`, the per-task
> `metrics/quality_log.jsonl` record with its `composite_score` in `[0, 1]` (`W_OUTPUT_VALID` /
> `W_LATENCY_PCT` / `W_RETRY` / `W_COST_PCT`, `_pct`, `_retry_rate`), the shadow-evaluation agent
> (`SCORES_LOG = knowledge/scores.jsonl`, `SH`), and the unsampled post-task scorer that combined
> `retry_count` / `tool_call_efficiency` / `latency_zscore` (30-day mean and stdev, clipped at ±3σ) /
> `output_completeness` and exposed `metrics quality --last 7d --by task_type` and
> `metrics quality --flag-outliers`.

## 2. Post-task quality scorer

A post-task `QualityScorer` runs **after** completion for every completed task — it is not sampled,
and it does not replace the exit gate. It appends one record per task to `metrics/quality.jsonl`.

### 2.1 Sub-scores

Four weighted sub-scores are computed per task; each is emitted as `0` or its full weight, so the
composite is a plain sum:

1. **`verification`** — **40**. `1` if a downstream validator or assertion over the task's artifact
   passed, else `0`. Tasks with no declared validator score `0` and are tagged
   `verification: "absent"` so they can be excluded from triage.
2. **`retry`** — **20**. `1` if `retry_count == 0`, else `0`.
3. **`latency`** — **20**. `1` if `observed_latency <= p90_latency[task_type]`, else `0`. The p90 is
   computed per `task_type` over the trailing 30 days and cached.
4. **`cost`** — **20**. `1` if `token_cost <= 1.5 * median_token_cost[task_type]`, else `0`. The
   median is computed per `task_type` over the trailing 30 days and cached.

### 2.2 Aggregate

`quality_score = verification + retry + latency + cost`, in `[0, 100]`, emitted alongside the binary
`exit_code`, the `task_type`, the `task_id`, the raw sub-score inputs (`retry_count`,
`observed_latency`, `p90_latency`, `token_cost`, `median_token_cost`), and the timestamp.

### 2.3 Exposure

- `metrics quality --daily` — the **daily mean** `quality_score` over the trailing window.
- `metrics quality --by task_type` — per-`task_type` mean over the trailing window.

## 3. Success definition

In `src/agents/runner.py`, success is no longer the bare exit code:

```python
success = exit_code == 0 and quality_score >= 60
```

`quality_score` is the value produced by `QualityScorer` for that task. A task with
`exit_code == 0` and `quality_score < 60` is recorded as `success: false` with
`failure_reason: "quality"`, and the exit code is preserved in the record so the two causes stay
distinguishable.