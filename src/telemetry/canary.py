```yaml
# config/canaries.yaml
# Synthetic canary runner definition.
# Deterministic tasks executed against the live tool chain on a fixed cadence.
# Results are appended to telemetry/canary_results.jsonl.
# Two consecutive failures of the same canary -> canary_breach event + metric suppression.

version: 1
name: synthetic_canary_runner

runner:
  target: live_tool_chain          # executes against the real tool chain, not a stub
  mode: sequential                 # deterministic ordering; no parallel skew in latency
  isolation: fresh_context_per_task
  retries: 0                       # retries would mask the failure signal
  timeout_default_ms: 5000
  seed: 1337                       # fixed seed for any randomized payload generation
  clock: utc
  record_latency: true
  latency_fields: [queue_ms, exec_ms, total_ms]

schedule:
  cron: "*/15 * * * *"             # every 15 minutes
  timezone: UTC
  jitter_ms: 0                     # deterministic; no jitter
  overlap_policy: skip_if_running
  catch_up: none                   # missed ticks are dropped, not replayed

telemetry:
  sink: telemetry/canary_results.jsonl
  format: jsonl
  append: true
  flush_after_each: true
  retention_days: 30
  fields:
    - ts
    - run_id
    - canary_id
    - task_type
    - status            # pass | fail
    - latency_ms
    - error_class
    - consecutive_failures
    - suppressed
    - breach_event_id

breach:
  consecutive_failure_threshold: 2
  event_name: canary_breach
  emit_on: second_consecutive_failure
  event_fields: [canary_id, task_type, failures, first_failed_at, last_failed_at, run_ids, last_error]
  recover_on: first_pass            # resets consecutive_failures to 0
  suppress_from_success_rate: true
  suppression_scope:
    applies_to: [success_rate, availability, slo_compliance]
    excludes: [latency_percentiles, error_budget_burn]
    note: Suppressed samples are excluded from real-traffic success-rate math; they remain in latency and error-budget views.
  suppress_unbreached: false        # only the breaching canary's samples are suppressed, not the whole run

canaries:
  - id: canary_text_summarize
    task_type: summarize
    description: Deterministic summarization of a fixed 512-token corpus.
    input:
      text: "CANARY-FIXTURE-SUMMARIZE-0001"
      max_tokens: 64
    expect:
      status: pass
      output_contains: ["CANARY-FIXTURE-SUMMARIZE-0001"]
      max_latency_ms: 4000

  - id: canary_tool_invoke
    task_type: tool_invoke
    description: Single deterministic tool call with pinned arguments.
    input:
      tool: echo
      args: { payload: "CANARY-FIXTURE-TOOL-0001" }
    expect:
      status: pass
      output_contains: ["CANARY-FIXTURE-TOOL-0001"]
      max_latency_ms: 2000

  - id: canary_retrieval_lookup
    task_type: retrieve
    description: Exact-key lookup against the pinned canary index.
    input:
      index: canary_fixtures
      key: "canary-retrieval-0001"
    expect:
      status: pass
      output_contains: ["canary-retrieval-0001"]
      max_latency_ms: 1500

  - id: canary_classification
    task_type: classify
    description: Binary classification of a fixed labeled string.
    input:
      text: "CANARY-FIXTURE-CLASSIFY-POSITIVE-0001"
      label_set: [positive, negative]
    expect:
      status: pass
      output_equals: positive
      max_latency_ms: 2000

  - id: canary_embedding
    task_type: embed
    description: Deterministic embedding of a fixed string; dimension and norm pinned.
    input:
      text: "CANARY-FIXTURE-EMBED-0001"
      model: canary-embed-v1
    expect:
      status: pass
      vector_dim: 256
      max_latency_ms: 2500

  - id: canary_transform
    task_type: transform
    description: Pure string transform with a known output.
    input:
      op: upper
      text: "canary-fixture-transform-0001"
    expect:
      status: pass
      output_equals: "CANARY-FIXTURE-TRANSFORM-0001"
      max_latency_ms: 1000

  - id: canary_chain_multi_step
    task_type: chain
    description: Three-step deterministic chain (transform -> classify -> summarize).
    input:
      steps: [transform, classify, summarize]
      text: "CANARY-FIXTURE-CHAIN-0001"
    expect:
      status: pass
      steps_completed: 3
      max_latency_ms: 6000

  - id: canary_stream_incremental
    task_type: stream
    description: Streaming completion over a fixed prompt; chunk count pinned.
    input:
      prompt: "CANARY-FIXTURE-STREAM-0001"
      max_chunks: 4
    expect:
      status: pass
      chunks_gte: 1
      max_latency_ms: 5000

  - id: canary_validation
    task_type: validate
    description: Schema validation of a known-good fixture payload.
    input:
      schema: canary_fixture_v1
      payload: { id: "canary-validate-0001", ok: true }
    expect:
      status: pass
      valid: true
      max_latency_ms: 1000

  - id: canary_export_artifact
    task_type: export
    description: Deterministic artifact export to the canary scratch bucket.
    input:
      format: json
      body: { canary: "canary-export-0001" }
    expect:
      status: pass
      artifact_exists: true
      max_latency_ms: 3000

  # ---- edge cases ----

  - id: canary_edge_empty_input
    task_type: empty_input
    description: Edge case - empty input must fail cleanly, not hang or crash.
    input:
      text: ""
    expect:
      status: pass            # canary "passes" when the system handles it as specified
      error_class: empty_input
      max_latency_ms: 1500

  - id: canary_edge_malformed_args
    task_type: malformed_args
    description: Edge case - malformed argument blob must return a typed parse error.
    input:
      tool: echo
      args_raw: "{not-json:::"
    expect:
      status: pass
      error_class: malformed_args
      max_latency_ms: 1500

  - id: canary_edge_oversized_payload
    task_type: oversized_payload
    description: Edge case - payload above the accepted limit must be rejected deterministically.
    input:
      payload_bytes: 2097153      # 2 MiB + 1 byte, over the 2 MiB limit
      limit_bytes: 2097152
    expect:
      status: pass
      error_class: payload_too_large
      max_latency_ms: 3000

  - id: canary_edge_timeout
    task_type: timeout
    description: Edge case - deliberately slow dependency must trip the per-task timeout.
    input:
      tool: sleep
      args: { seconds: 10 }
      timeout_ms: 1000
    expect:
      status: pass
      error_class: timeout
      latency_ms_between: [900, 2500]

  - id: canary_edge_dependency_down
    task_type: dependency_down
    description: Edge case - pinned unreachable dependency must degrade, not cascade.
    input:
      dependency: canary-dep-offline
      endpoint: "http://127.0.0.1:9/"
      timeout_ms: 