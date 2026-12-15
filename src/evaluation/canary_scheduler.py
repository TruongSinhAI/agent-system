```yaml
# =============================================================================
# tests/canary/tasks.yaml
#
# CANARY SUITE
# -----------------------------------------------------------------------------
# A curated set of deliberately difficult tasks used to detect regressions in
# prompts, rules, and tools before a change is promoted.
#
# Every canary is executed against the CURRENT BASELINE SNAPSHOT so that results
# are comparable run-over-run. Results are recorded as pass/fail per canary,
# diffed against the previous run, and surfaced through:
#
#   * `canary report`  -- CLI command (see `report:` block below)
#   * Dashboard widget -- "Canary Suite" tile (see `report.dashboard:` below)
#
# Promotion gating: any prompt/rule/tool change that regresses a previously
# PASSING canary is blocked (see `promotion_gate:` below).
# =============================================================================

schema_version: "1.0"
suite:
  id: canary
  name: "Canary Suite"
  description: >
    Adversarial task set covering malformed input, missing dependencies,
    oversized payloads, ambiguous instructions, failing tools, and
    boundary-value conditions. Not intended to measure average quality --
    only to catch breakage that ordinary evals miss.
  owner: "platform-reliability"
  tags: [adversarial, regression, nightly, gate]

# =============================================================================
# EXECUTION POLICY
# =============================================================================
execution:
  # Each canary runs against the current baseline snapshot, then against the
  # candidate under test. Both runs are recorded so diffs are apples-to-apples.
  baseline:
    resolution: "current_promoted_snapshot"     # resolve at run start, pin for the run
    fallback: "last_known_good_snapshot"        # if no promoted snapshot exists
    pin: true                                   # never re-resolve mid-run
    recorded_as: "baseline_snapshot_id"

  concurrency: 4
  retries: 1                                    # at most one retry; second failure = fail
  retry_marks_flaky: true
  timeout_per_task_seconds: 180
  suite_timeout_seconds: 1800
  fail_fast: false                              # always run the full suite for a complete diff
  temperature: 0.0
  seed_policy: "fixed_per_task"                 # deterministic unless task opts out
  model_policy: "pinned_default"                # override only via `execution.model_override`

  model_override: null

  artifacts:
    retain: 30                                  # days
    capture:
      - stdout
      - stderr
      - transcript
      - tool_call_log
      - token_usage
      - prompt_diff
      - resolved_snapshot_id

# =============================================================================
# SCHEDULE
# =============================================================================
schedule:
  nightly:
    enabled: true
    cron: "17 3 * * *"                          # 03:17 UTC daily
    timezone: "UTC"
    against: "current_promoted_snapshot"
    notify:
      - channel: "#canary-alerts"
        on: [regression, new_failure, suite_error]
      - channel: "email:platform-reliability@"
        on: [regression, suite_error]

  on_change:
    enabled: true
    # Runs the