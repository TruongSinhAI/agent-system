# canary/suites/core.yaml
# Representative canary suite. Tasks are auto-populated from telemetry:
# the 18 entries below are the highest-volume task_types over the trailing 7d
# window (see `telemetry` block for the selection rule and refresh cadence).
version: 1
suite: core
description: >
  Core canary suite. Executes against the current build on a 15-minute
  schedule and as a pre-deploy hook. Asserts per-task success and p95
  latency within 1.5x of the stored baseline. Regressions are appended to
  canary/alerts.jsonl and a diff of regressed tasks / latency buckets is
  printed to stdout.

schedule:
  cron: "*/15 * * * *"
  timezone: UTC
  timeout_seconds: 300
  concurrency: 4
  warmup_requests: 2
  min_samples_per_task: 20

hooks:
  pre_deploy:
    command: system canary run --suite core --blocking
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
  max_tasks: 20
  refresh: daily

baseline:
  path: canary/baselines.json
  metric: p95_latency_ms
  tolerance_multiplier: 1.5
  buckets:
    - fast        # p95 < 250ms
    - medium      # 250ms <= p95 < 1000ms
    - slow        # p95 >= 1000ms

alerts:
  path: canary/alerts.jsonl
  format: jsonl
  emit_on: [task_failure, latency_regression]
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
      bucket: medium

  - id: rerank_batch
    task_type: rerank.score
    telemetry_share: 0.022
    sample:
      candidates: 64
    assert:
      success: true
      p95_latency_ms: 310
      bucket: medium

  - id: summarize_short
    task_type: summarize.text
    telemetry_share: 0.035
    sample:
      input_tokens: 900
      max_tokens: 128
    assert:
      success: true
      p95_latency_ms: 640
      bucket: medium

  - id: summarize_long
    task_type: summarize.text
    telemetry_share: 0.018
    sample:
      input_tokens: 8000
      max_tokens: 256
    assert:
      success: true
      p95_latency_ms: 3400
      bucket: slow

  - id: classify_single_label
    task_type: classify.text
    telemetry_share: 0.026
    sample:
      labels: 12
      input_tokens: 180
    assert:
      success: true
      p95_latency_ms: 170
      bucket: fast

  - id: extract_entities
    task_type: extract.entities
    telemetry_share: 0.019
    sample:
      input_tokens: 600
      schema: person_org_loc
    assert:
      success: true
      p95_latency_ms: 380
      bucket: medium

  - id: translate_en_es
    task_type: translate.text
    telemetry_share: 0.014
    sample:
      source: en
      target: es
      input_tokens: 400
    assert:
      success: true
      p95_latency_ms: 520
      bucket: medium

  - id: codegen_function
    task_type: code.generate
    telemetry_share: 0.016
    sample:
      language: python
      max_tokens: 320
    assert:
      success: true
      p95_latency_ms: 900
      bucket: medium

  - id: code_edit_patch
    task_type: code.edit
    telemetry_share: 0.011
    sample:
      diff_lines: 40
    assert:
      success: true
      p95_latency_ms: 1100
      bucket: slow

  - id: guardrail_check
    task_type: guardrail.check
    telemetry_share: 0.031
    sample:
      input_tokens: 220
      rules: default
    assert:
      success: true
      p95_latency_ms: 110
      bucket: fast

  - id: moderation_batch
    task_type: moderation.score
    telemetry_share: 0.013
    sample:
      batch: 32
    assert:
      success: true
      p95_latency_ms: 290
      bucket: medium