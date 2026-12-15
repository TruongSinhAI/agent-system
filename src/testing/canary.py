```yaml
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
  require_all_task_types: true
  min_canaries_per_task_type: 1
  max_canaries_per_task_type: 2
  fail_build_on_gap: true

# -----------------------------------------------------------------------------
# Scheduling
# -----------------------------------------------------------------------------
schedule:
  cron: "*/15 * * * *"          # every 15 minutes
  timezone: UTC
  jitter_seconds: 30            # spread launches, avoid thundering herd
  concurrency: 4                # canaries executed in parallel per tick
  timeout_per_canary_seconds: 180
  timeout_suite_seconds: 900    # hard kill; a hung suite is itself a failure
  overlap_policy: skip          # never stack two ticks; log `skipped_overlap`
  retry:
    attempts: 2
    backoff_seconds: [10, 30]
    retry_on: [transient_network, rate_limit]
    # NOTE: retries must NOT mask a fault that was intentionally injected.
    # Injected faults are excluded from retry classification.
  maintenance_windows:
    - name: deploy-freeze
      cron: "0 3 * * 0"
      action: pause_and_record   # record a `paused` tick so gaps are visible
  catch_up: none                 # never replay missed ticks

# -----------------------------------------------------------------------------
# Runtime environment / pinning (determinism depends on this)
# -----------------------------------------------------------------------------
environment:
  sandbox:
    image: registry.internal/canary-runner:2024.11-rc3
    network: egress-proxy-only
    filesystem: ephemeral-tmpfs
    cpu_limit: "500m"
    memory_limit: "1Gi"
  model:
    provider: internal-gateway
    model_id: assistant-primary
    temperature: 0
    top_p: 1
    seed: 1337
    pin_prompt_version: true     # resolve prompt hash at run start, record it
  toolchain:
    python: "3.11.9"
    node: "20.14.0"
    lockfile: requirements.lock
  fixtures:
    root: config/canary_fixtures/
    integrity: sha256            # fixture drift => `fixture_corrupted` signal
  secrets:
    - name: CANARY_TOKEN
      scope: canary-only
      never_shared_with: production
  env_marker:
    SYNTHETIC_RUN: "true"        # must be set; runs missing it are rejected

# -----------------------------------------------------------------------------
# Fault injection harness
# Each fault type has a deterministic injector. Injected faults are asserted
# on BOTH sides: the failure must occur, and it must occur with the expected
# signal class.
# -----------------------------------------------------------------------------
fault_injectors:
  timeout:
    mechanism: egress-proxy-delay
    params: { delay_ms: 200000, drop_after_ms: 10000 }
    asserts: [signal_class:timeout, latency_bucket:">10s"]
  malformed_input:
    mechanism: fixture-mutation
    params: { mutation: byte_flip, offset: 17, target: payload.json }
    asserts: [signal_class:invalid_input, no_silent_success: true]
  missing_dependency:
    mechanism: sandbox-import-blocklist
    params: { blocked_modules: ["numpy", "pandas", "jq"] }
    asserts: [signal_class:dependency_missing, error_matches:"ModuleNotFoundError|command not found"]
  permission_denied:
    mechanism: filesystem-acl
    params: { path: "/workspace/**", mode: "0000" }
    asserts: [signal_class:permission_denied, error_matches:"EACCES|Permission denied"]
  rate_limit:
    mechanism: gateway-throttle
    params: { status: 429, retry_after_seconds: 90, quota: 0 }
    asserts: [signal_class:rate_limited, surfaced_retry_after: true]
  none:
    mechanism: passthrough
    params: {}
    asserts: []

# -----------------------------------------------------------------------------
# Canary definitions (13 canaries, 1 per real task_type)
# `expected` blocks are the determinism contract. `expect_failure` describes the
# signal that a healthy detection pipeline MUST surface for this canary.
# -----------------------------------------------------------------------------
canaries:

  # --- code_generation -------------------------------------------------------
  - id: CNR-001-code-generation-happy
    title: Deterministic Fibonacci module generation
    task_type: code_generation
    priority: P0
    fixture: config/canary_fixtures/001_code_generation/input.json
    prompt_version: codegen@v4
    fault_injection: none
    expected:
      mode: exact_match
      golden: config/canary_fixtures/001_code_generation/golden.py
      normalize: [strip_trailing_ws, normalize_line_endings]
      assert_sha256: "9f2c1b7d5a8e