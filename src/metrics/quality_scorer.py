# Quality Scoring: per-task 0-100 quality score in `metrics/quality.db`

## 1. Purpose

Binary `success`/`failure` is uninformative at 100%: every task passes the runner's exit gate, so the
flag carries no signal about artifact quality. It is retained as the exit gate only, and is now
reported **alongside** a graded quality score in `[0, 100]` computed from four signals:

1. **output length/structure conformance** to the task's expected schema,
2. **number of tool retries** for the task,
3. **wall-clock time vs. the p50 baseline** for that `task_type`,
4. **a cheap LLM-judge rubric call**, made on a **10% random sample** of tasks.

Scores are persisted per task in `metrics/quality.db` (SQLite) and exposed through
`system quality --window 7d`, which returns the window **mean**, the window **p10**, and the
**worst-10 tasks**.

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
> `W_LATENCY_PCT` / `W_RETRY` / `W_COST_PCT`, `_pct`, `_retry_rate`), and the shadow-evaluation agent
> (`SCORES_LOG = knowledge/scores.jsonl`, `SH

## 2. Post-task quality scorer

A post-task quality scorer runs **after** the binary success check for every completed task — it is
not sampled, and it does not replace the exit gate. It appends one record per task to
`metrics/quality.jsonl`.

### 2.1 Sub-scores

Four sub-scores are computed per task:

1. **`retry_count`** — number of tool retries issued for the task. `0` means a clean run; each
   retry decays the sub-score.
2. **`tool_call_efficiency`** — `minimal_tool_count / actual_tool_count`, clamped to `[0, 1]`, where
   `minimal_tool_count` is the per-`task_type` floor recorded in the task contract.
3. **`latency_zscore`** — `(observed_latency - mean_30d) / stdev_30d` against the **30-day** mean and
   standard deviation for that `task_type`, mapped onto `[0, 1]` and clipped at ±3σ.
4. **`output_completeness`** — schema and length conformance against the task's **expected output
   contract** (required keys, declared types, minimum/maximum length).

### 2.2 Aggregate

The four sub-scores are combined into a single `quality_score` in `[0, 100]`, emitted alongside the
binary `success` flag, the `task_type`, the `task_id`, the raw sub-score inputs, and the timestamp.

### 2.3 Exposure

- `metrics quality --last 7d --by task_type` — per-`task_type` aggregate quality over the trailing
  7 days.
- `metrics quality --flag-outliers` — lists the **worst 10% of tasks per `task_type`** in the window,
  for triage.