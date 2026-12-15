```yaml
# evaluation/outcome_policy.yaml
# Outcome classification, metrics, and validation policy.
#
# NOTE: The previous single boolean `success` flag has been removed.
# It cannot distinguish an independently confirmed result from one that
# merely reported no exception, nor can it express "finished, but only
# after retries / fallbacks / timeouts / manual intervention".

version: 2

outcome:
  # 4-level enum. Replaces the former binary `success: true|false`.
  enum:
    - VERIFIED_SUCCESS
    - UNVERIFIED_SUCCESS
    - DEGRADED
    - FAILED

  definitions:
    VERIFIED_SUCCESS:
      description: >
        Task completed and success is confirmed by at least one
        machine-checkable assertion (see validation.hardening_rules).
      terminal: true
      counts_as: [success, verified_success]

    UNVERIFIED_SUCCESS:
      description: >
        Task reported completion but no machine-checkable assertion
        exists or no assertion passed. Reported success is taken on trust.
      terminal: true
      counts_as: [reported_success]
      # Never satisfies a strict-verification gate.
      satisfies_verified_gate: false

    DEGRADED:
      description: >
        Task reached a terminal state without hard failure, but only via a
        non-happy path: retries, fallbacks, timeouts, degraded/partial mode,
        or manual intervention. Result may be correct but is not clean.
      terminal: true
      counts_as: [success, degraded]
      satisfies_verified_gate: false
      promote_to: VERIFIED_SUCCESS   # only if assertions pass AND no degradation signals

    FAILED:
      description: Task did not complete, or completed with an unrecovered error.
      terminal: true
      counts_as: [failure]

  # Signals that force DEGRADED even when assertions pass.
  degradation_signals:
    - retries_exhausted_but_recovered      # retry_count > 0 and task eventually succeeded
    - fallback_path_used                   # primary implementation abandoned
    - timeout_recovered                    # deadline hit, then recovered
    - partial_completion                   # subset of requested steps completed
    - manual_intervention                  # human edit, re-run, or override
    - feature_flag_disabled_fallback
    - degraded_dependency                  # upstream served stale/partial data
    - schema_coerced_output                # output repaired to fit schema

  precedence:
    # First matching rule wins.
    - if: hard_failure or no_terminal_state
      then: FAILED
    - if: any(degradation_signals)
      then: DEGRADED
    - if: at_least_one_assertion_passed
      then: VERIFIED_SUCCESS
    - if: reported_success_without_assertion
      then: UNVERIFIED_SUCCESS
    - default: UNVERIFIED_SUCCESS   # never default to verified

metrics:
  # All rates are computed over tasks in scope; `denominator` is explicit.
  denominator: tasks_in_scope

  primary:
    - name: success_rate
      formula: count(outcome in [VERIFIED_SUCCESS, UNVERIFIED_SUCCESS, DEGRADED]) / denominator
      note: Headline completion rate. Suppressed in reporting unless emitted
            alongside unverified_rate and degraded_rate.

    - name: verified_success_rate
      formula: count(outcome == VERIFIED_SUCCESS) / denominator

    - name: unverified_rate
      formula: count(outcome == UNVERIFIED_SUCCESS) / denominator
      note: First-class. Share of tasks whose success is only self-reported.
            Treated as measurement debt, not as wins.

    - name: degraded_rate
      formula: count(outcome == DEGRADED) / denominator
      note: First-class. Share of tasks that only completed via a non-happy path.

    - name: failure_rate
      formula: count(outcome == FAILED) / denominator

  invariants:
    - verified_success_rate + unverified_rate + degraded_rate + failure_rate == 1.0
    - success_rate == verified_success_rate + unverified_rate + degraded_rate
    - verified_success_rate <= success_rate
    - unverified_rate + degraded_rate == 1.0 - (verified_success_rate + failure_rate)

  reporting:
    # A success_rate alone is not publishable.
    require_co_metrics: [verified_success_rate, unverified_rate, degraded_rate, failure_rate]
    hide_success_rate_if_missing_co_metrics: true

validation:
  # Machine-checkable assertions. At least one must pass for VERIFIED_SUCCESS.
  assertions:
    - id: exit_code_zero
      check: process.exit_code == 0
      machine_checkable: true

    - id: schema_valid_output
      check: json_schema_validate(output, artifact.schema) == VALID
      machine_checkable: true

    - id: non_empty_artifact
      check: artifact.exists and artifact.size_bytes > 0
      machine_checkable: true

    - id: test_pass
      check: test_runner.result == PASSED and test_runner.failed == 0
      machine_checkable: true

  hardening_rules:
    - id: verified_requires_assertion
      severity: enforce            # blocks the label, not just warns
      rule: >
        Any task labelled VERIFIED_SUCCESS MUST have at least one
        machine-checkable assertion that passed. If no assertion is
        configured, or all configured assertions are absent/failed/
        unevaluated, the outcome is downgraded to UNVERIFIED_SUCCESS.
      on_violation: downgrade
      downgrade_to: UNVERIFIED_SUCCESS
      audit:
        emit_event: outcome.downgraded
        fields: [task_id, requested_outcome, applied_outcome, reason, missing_assertions]
        include_in_report: true

    - id: unverified_never_satisfies_gate
      severity: enforce
      rule: >
        UNVERIFIED_SUCCESS does not satisfy any gate, threshold, or
        acceptance criterion that requires VERIFIED_SUCCESS.

    - id: degraded_blocks_verified
      severity: enforce
      rule: >
        Any task exhibiting a degradation_signal is DEGRADED and cannot be
        labelled VERIFIED_SUCCESS even if assertions pass.

    - id: no_manual_upgrades
      severity: enforce
      rule: >
        Outcomes may not be manually promoted to VERIFIED_SUCCESS. Manual
        intervention is itself a degradation signal and forces DEGRADED.

    - id: assertion_must_be_machine_checkable
      severity: enforce
      rule: >
        Human judgement, LLM self-grading, and log-scan heuristics are not
        machine-checkable and cannot support VERIFIED_SUCCESS.
      downgrade_to: UNVERIFIED_SUCCESS

  # Legacy compatibility: the old boolean flag is derived, never authoritative.
  legacy_migration:
    removed_field: success
    derive_success_from: outcome
    mapping:
      VERIFIED_SUCCESS: true
      UNVERIFIED_SUCCESS: true
      DEGRADED: true
      FAILED: false
    note: >
      Consumers still reading `success` receive a derived boolean, but are
      flagged `legacy_view: true` and are excluded from verified gates.
```