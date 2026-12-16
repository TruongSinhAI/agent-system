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