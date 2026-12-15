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
 