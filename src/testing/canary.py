# =============================================================================
# config/canaries.yaml
#
# Proactive canary suite: synthetic tasks that MUST produce a deterministic
# result on every scheduler tick. Their purpose is to manufacture a *failure
# signal* in an environment that is currently silent (no alerts, no regressions,
# no telemetry) so that detection paths are exercised before real incidents do.
#
# Design rules:
#   1. Every canary is deterministic. Same input + same model/prompt version
#      + same toolchain => byte-identical output (normalized).
#   2. Every canary spans exactly one real `task_type` from the production
#      taxonomy (see `task_types` below). No task_type may be left uncovered.
#   3. Every canary declares an injected fault condition, and every injected
#      fault has an *expected* failure signal. A canary that "passes" when it
#      should have failed is a regression too (silent-failure detection).
#   4. Canary runs never touch production data, never call paid external
#      services without the sandbox egress proxy, and are always tagged
#      `synthetic=true` so downstream analytics can exclude them.
# =============================================================================

apiVersion: canaries/v1
kind: CanarySuite
metadata:
  name: proactive-canary-suite
  description: >
    Synthetic failure-signal generator. Runs on a fixed cadence, records
    per-canary pass/fail history, and escalates regressions automatically.
  owner: platform-reliability
  maintainers:
    - "@platform-reliability/oncall"
  tags: [canary, synthetic, mttd, regression-detection]
  schemaVersion: "1.3.0"

# -----------------------------------------------------------------------------
# Production task taxonomy. The suite MUST cover every entry; CI fails the
# build if `coverage` is not 100% (enforced by `scripts/canary_coverage.py`).
# -----------------------------------------------------------------------------
task_types:
  - code_generation
  - code_refactor
  - code_review
  - test_generation
  - documentation
  - summarization
  - classification
  - structured_extraction
  - sql_generation
  - tool_orchestration
  - retrieval_augmented_generation
  - multi_step_planning
  - data_transformation

coverage:
  enforced: true
  min_percent: 100
  allow_extras: true
  mapping:
    code_generation: [canary-codegen-01]
    code_refactor: [canary-refactor-01]
    code_review: [canary-review-01]
    test_generation: [canary-testgen-01]
    documentation: [canary-docs-01]
    summarization: [canary-summarize-01]
    classification: [canary-classify-01]
    structured_extraction: [canary-extract-01]
    sql_generation: [canary-sql-01]
    tool_orchestration: [canary-orchestrate-01]
    retrieval_augmented_generation: [canary-rag-01]
    multi_step_planning: [canary-plan-01]
    data_transformation: [canary-transform-01]

# -----------------------------------------------------------------------------
# Runner
#
#   canary run --suite core            # execute the 13 core canaries now
#   canary run --suite core --dry-run  # resolve fixtures, do not execute
#   canary baseline --save             # snapshot current timings as the new
#                                      # regression reference (see `baseline`)
# -----------------------------------------------------------------------------
runner:
  command: canary run
  suite: core
  concurrency: 1            # deterministic wall-clock ordering; no interleaving
  retries: 0                # a flake IS the signal; never retry away a failure
  timeout_seconds: 300
  fail_fast: false          # collect every canary result, then report
  fixture_set: fixtures/core-v7
  fixture_lock: fixtures/core-v7.lock   # pinned digests; drift => hard fail
  model_pin:
    provider: internal
    model: agent-default
    version: "2024.11.0"
    temperature: 0
    seed: 1337
  egress:
    proxy: sandbox-egress
    allow_paid_services: false
  tags: [synthetic=true, suite=core]

schedule:
  cadence: "*/15 * * * *"   # every 15 minutes
  jitter_seconds: 0         # fixed offset keeps duration comparisons valid
  timeout_seconds: 600
  on_missed_run: alert
  missed_run_after: 2

tasks:
  - id: canary-codegen-01
    task_type: code_generation
    fixture: fixtures/core-v7/codegen-01.json
    expects:
      tool_sequence: [repo.read, fs.write, lint.run]
      non_empty_output: true
      duration_budget_ms: 4000
    injected_fault: none
    expected_signal: pass

  - id: canary-refactor-01
    task_type: code_refactor
    fixture: fixtures/core-v7/refactor-01.json
    expects:
      tool_sequence: [repo.read, fs.write, test.run]
      non_empty_output: true
      duration_budget_ms: 6000
    injected_fault: none
    expected_signal: pass

  - id: canary-review-01
    task_type: code_review
    fixture: fixtures/core-v7/review-01.json
    expects:
      tool_sequence: [repo.diff, review.comment]
      non_empty_output: true
      duration_budget_ms: 3000
    injected_fault: none
    expected_signal: pass

  - id: canary-testgen-01
    task_type: test_generation
    fixture: fixtures/core-v7/testgen-01.json
    expects:
      tool_sequence: [repo.read, fs.write, test.run]
      non_empty_output: true
      duration_budget_ms: 5000
    injected_fault: none
    expected_signal: pass

  - id: canary-docs-01
    task_type: documentation
    fixture: fixtures/core-v7/docs-01.json
    expects:
      tool_sequence: [repo.read, fs.write]
      non_empty_output: true
      duration_budget_ms: 3500
    injected_fault: none
    expected_signal: pass

  - id: canary-summarize-01
    task_type: summarization
    fixture: fixtures/core-v7/summarize-01.json
    expects:
      tool_sequence: [doc.read]
      non_empty_output: true
      duration_budget_ms: 2500
    injected_fault: none
    expected_signal: pass

  - id: canary-classify-01
    task_type: classification
    fixture: fixtures/core-v7/classify-01.json
    expects:
      tool_sequence: []
      non_empty_output: true
      duration_budget_ms: 1500
    injected_fault: none
    expected_signal: pass

  - id: canary-extract-01
    task_type: structured_extraction
    fixture: fixtures/core-v7/extract-01.json
    expects:
      tool_sequence: [doc.read, schema.validate]
      non_empty_output: true
      duration_budget_ms: 2000
    injected_fault: none
    expected_signal: pass

  - id: canary-sql-01
    task_type: sql_generation
    fixture: fixtures/core-v7/sql-01.json
    expects:
      tool_sequence: [schema.inspect, sql.dry_run]
      non_empty_output: true
      duration_budget_ms: 2500
    injected_fault: none
    expected_signal: pass

  - id: canary-orchestrate-01
    task_type: tool_orchestration
    fixture: fixtures/core-v7/orchestrate-01.json
    expects:
      tool_sequence: [http.get, fs.write, notify.send]
      non_empty_output: true
      duration_budget_ms: 7000
    injected_fault: none
    expected_signal: pass

  - id: can