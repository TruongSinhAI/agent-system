# canary/suites/core.yaml
# Representative canary suite. The runner executes a fixed set of 15
# representative tasks (mirrored to `tests/canary/tasks.yaml`) on the cron
# schedule below or via `--canary`, and diffs each result against
# `tests/canary/baseline.json` for output shape, latency, and quality score.
# The 15 entries below are the highest-volume task_types over the trailing 7d
# window (see `telemetry` block for the selection rule and refresh cadence).
version: 1
suite: core
description: >
  Core canary suite. Executes a fixed set of 15 representative tasks against
  the current build on a 15-minute schedule and as a pre-deploy hook. Diffs
  each task's output shape, p95 latency, and quality score against the stored
  baseline. Any regression exits non-zero and writes a report to
  reports/canary_<date>.md; a diff of regressed tasks / latency buckets is
  printed to stdout.

schedule:
  cron: "*/15 * * * *"
  timezone: UTC
  timeout_seconds: 300
  concurrency: 4
  warmup_requests: 2
  min_samples_per_task: 20

runner:
  tasks_file: tests/canary/tasks.yaml
  baseline_file: tests/canary/baseline.json
  invoke:
    scheduled: schedule.cron
    manual: system canary run --suite core --canary
  diff_on:
    - output_shape
    - latency
    - quality_score
  on_regression:
    exit_code: 1
    report: reports/canary_<date>.md
    report_sections: [summary, regressed_tasks, latency_buckets, quality_scores, raw_diff]
  update_baseline:
    command: system canary update-baseline --suite core
    requires_reason: true
    note: >
      Re-baselines intentionally after a deliberate change; records reason,
      git revision, and timestamp in the baseline file.

hooks:
  pre_deploy:
    command: system canary run --suite core --canary --blocking
    timeout_seconds: 600
    on_failure: block_deploy
    retry:
      attempts: 2
      backoff_seconds: 30

telemetry:
  source: telemetry/tasks.jsonl
  selection: top_by_volume
  window: 7d
  min_volume: 1000
  max_tasks: 15
  refresh: daily

baseline:
  path: tests/canary/baseline.json
  metrics:
    latency: p95_latency_ms
    quality: quality_score
  tolerance_multiplier: 1.5
  quality_tolerance: 0.02
  shape_check: strict
  buckets:
    - fast        # p95 < 250ms
    - medium      # 250ms <= p95 < 1000ms
    - slow        # p95 >= 1000ms

alerts:
  path: canary/alerts.jsonl
  format: jsonl
  emit_on: [task_failure, latency_regression, quality_regression, shape_mismatch]
  diff_output: stdout

tasks:
  - id: chat_completion_short
    task_type: chat.completion
    telemetry_share: 0.241
    sample:
      prompt_tokens: 120
      max_tokens: 64
      stream: false
    assert:
      success: true
      p95_latency_ms: 420
      quality_score: 0.94
      bucket: medium

  - id: chat_completion_long
    task_type: chat.completion
    telemetry_share: 0.118
    sample:
      prompt_tokens: 3200
      max_tokens: 512
      stream: true
    assert:
      success: true
      p95_latency_ms: 2100
      quality_score: 0.91
      bucket: slow

  - id: embedding_small
    task_type: embedding.generate
    telemetry_share: 0.163
    sample:
      inputs: 32
      dims: 384
    assert:
      success: true
      p95_latency_ms: 90
      quality_score: 0.98
      bucket: fast

  - id: embedding_bulk
    task_type: embedding.generate
    telemetry_share: 0.074
    sample:
      inputs: 512
      dims: 1536
    assert:
      success: true
      p95_latency_ms: 1400
      quality_score: 0.97
      bucket: slow

  - id: tool_call_single
    task_type: tool.call
    telemetry_share: 0.088
    sample:
      tool: http.get
      iterations: 1
    assert:
      success: true
      p95_latency_ms: 260
      quality_score: 0.96
      bucket: medium

  - id: tool_call_chain
    task_type: tool.call
    telemetry_share: 0.041
    sample:
      tool: pipeline
      iterations: 6
    assert:
      success: true
      p95_latency_ms: 1800
      quality_score: 0.93
      bucket: slow

  - id: retrieval_topk_10
    task_type: retrieval.search
    telemetry_share: 0.067
    sample:
      top_k: 10
      index: docs_primary
    assert:
      success: true
      p95_latency_ms: 140
      quality_score: 0.95
      bucket: fast

  - id: retrieval_topk_100
    task_type: retrieval.search
    telemetry_share: 0.029
    sample:
      top_k: 100
      index: docs_primary
      rerank: true
    assert:
      success: true
      p95_latency_ms: 780
      quality_score: 0.92
      bucket: medium

  - id: rerank_batch
    task_type: rerank.score
    telemetry_share: 0.022
    sample:
      candidates: 64
    assert:
      success: true
      p95_latency_ms: 310
      quality_score: 0.94
      bucket: medium

  - id: summarize_short
    task_type: summarize.text
    telemetry_share: 0.035
    sample:
      input_tokens