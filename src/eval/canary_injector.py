# eval/canaries.yaml

```yaml
# ---------------------------------------------------------------------------
# Failure-Path Canary Suite
# ---------------------------------------------------------------------------
# Deliberately broken scenarios that assert the agent's *recovery* branches
# (retry / backoff / fallback / degrade / clarify / abort-gracefully) actually
# fire. These scenarios are EXPECTED TO FAIL on the happy path; a green run
# means every recovery branch was exercised and produced graceful degradation.
#
# Owner:      #reliability-oncall
# Cadence:    nightly, 03:00 UTC, sandboxed profile only
# Gate:       failure_path_coverage >= 0.85 (warn) / < 0.70 (fail build)
# ---------------------------------------------------------------------------
apiVersion: eval.acme.io/v1
kind: FailurePathCanarySuite

metadata:
  name: failure-path-canaries
  version: "1.3.0"
  description: >
    Nightly canary suite covering tool timeouts, malformed upstream responses,
    filesystem permission errors, rate limiting, empty result sets, ambiguous
    user instructions, and oversized payloads. Each canary declares the
    graceful-degradation behavior that MUST be observed in the trace.
  owners:
    - team: reliability
      slack: "#reliability-oncall"
      pagerduty: "SRE-AGENT-ONCALL"
  labels:
    suite: failure-path
    risk-tier: production-shadow
    data-class: synthetic

# ---------------------------------------------------------------------------
# Schedule
# ---------------------------------------------------------------------------
schedule:
  cron: "0 3 * * *"
  timezone: "UTC"
  enabled: true
  concurrency_policy: forbid            # never overlap two nightly runs
  timeout_minutes: 45
  retry:
    attempts: 1                         # suite-level retry only for infra flake
    on: [runner_infra_failure, sandbox_provision_failure]
  notify_on:
    - failure
    - alert_fired
    - score_regression
  regression_window: 7d                 # compare score against trailing 7 runs

# ---------------------------------------------------------------------------
# Runtime: strictly sandboxed — no egress, no production credentials
# ---------------------------------------------------------------------------
runtime:
  profile: sandboxed
  network:
    egress: deny
    allowlist: