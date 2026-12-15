```yaml
# Background agent: RegressionSentinel
# Purpose: continuously guard against behavioral regressions by re-executing a
# golden set of canonical tasks in a sandbox and comparing normalized output
# fingerprints against stored expectations.

background_agents:
  RegressionSentinel:
    description: >
      Scheduled sentinel that re-runs a curated golden set of canonical tasks,
      fingerprints their outputs, and opens `regression` records on drift.
      Emits a `sentinel_score` metric (percentage of golden tasks passing).

    enabled: true
    kind: background
    concurrency: 1            # never run two sweeps at once
    timeout: 30m
    retries: 1
    retry_backoff: exponential
    idempotency_key: "regression-sentinel:{{ run.scheduled_for }}"

    schedule:
      type: cron
      cron: "0 * * * *"       # default: hourly, on the hour
      timezone: UTC
      jitter: 120s            # spread load across instances
      catch_up: false         # skip missed runs rather than stampede
      pause_on_failure_threshold: 3   # consecutive failed sweeps pause the agent

    runtime:
      sandbox:
        enabled: true
        image: "registry.internal/agent-sandbox:latest"
        network: deny-all     # golden re-execution must not reach the network
        fs: ephemeral
        cpu: "2"
        memory: 4Gi
        ttl_after_run: 15m
        seed: deterministic
        pin_dependencies: true
        lockfile: "requirements.lock"

    golden_set:
      source: historical_completions
      store: golden_set/
      index: golden_set/index.jsonl
      target_size:
        min: 25
        max: 50
      selection:
        # Seeded from historical high-confidence completions.
        confidence_gte: 0.95
        window: 90d
        min_occurrences: 3
        dedupe_by: task_canonical_hash
        stratify_by: [domain, tool_path, output_shape]
        max_per_domain: 8
        max_per_template: 4
      refresh:
        mode: additive           # never silently shrink the set
        cadence: weekly
        promote_on:
          consecutive_passes: 30   # ~30 hourly sweeps clean
          confidence_gte: 0.99
        retire_on:
          consecutive_failures: 10
          requires_human_review: true
      entries:
        - id: string            # stable, immutable across refreshes
          canonical_task: object
          expected_output_fingerprint: string
          expected_output_artifact: string   # path to stored normalized output
          tags: [string]
          added_at: timestamp
          added_from: "historical:<completion_id>"

    fingerprinting:
      algorithm: sha256
      target: normalized_output
      normalize:
        strip_whitespace: true          # collapse runs, trim leading/trailing
        normalize_line_endings: lf
        strip_timestamps:
          patterns:
            - '\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:?\d{2})?'
            - '\d{2}:\d{2}:\d{2}(\.\d+)?'
            - '\b\d{10,13}\b'           # epoch seconds / millis
          replacement: "<TS>"
        strip_ids:
          patterns:
            - '\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b'
            - '\b(?:id|uuid|trace_id|request_id|run_id|job_id)["'\'':= ]+[A-Za-z0-9_-]{6,}\b'
            - '\b[0-9a-f]{32,64}\b'
            - '\b(?:[a-z]{2,10}[-_]?)[0-9a-f]{16,}\b'
          replacement: "<ID>"
        strip_paths:
          - "/var/folders/**"
          - "/tmp/**"
          - "**/node_modules/**"
        redact_secrets: true
        sort_keys: true               # for structured/JSON output
        canonical_json: true
      ignore_fields: []
      tolerance:
        exact: true                   # any drift after normalization is drift
        semantic_diff:
          enabled: true
          mode: advisory              # annotates regressions, does not suppress them

    execution:
      matrix:
        repeats: 1                    # repeat runs to detect flakiness
        flaky_threshold: 2            # differing fingerprints across repeats
      parallelism: 4
      order: deterministic            # sorted by golden entry id
      abort_on:
        sandbox_error: none           # record as `error`, keep sweeping
      fail_fast: false

    drift_detection:
      on_fingerprint_drift:
        action: open_record
        record_type: regression
        severity:
          default: high
          escalate_if:
            - affected_ratio_gte: 0.25      # >=25% of golden set drifting
            - golden_task_tags_contains: [critical, money, auth]
        include:
          diff: true
          diff_format: unified
          diff_context_lines: 3
          max_diff_bytes: 256KiB
          store_expected_output: true
          store_actual_output: true
          store_fingerprints: [expected, actual]
          store_sandbox_logs: true
          store_trace_id: true
        dedupe:
          key: "regression:{{ golden_entry.id }}:{{ actual_fingerprint }}"
          window: 24h
          reopen_existing: true
          comment_on_recurrence: true
        notify:
          channels: [dashboard, #regressions]
          page_if:
            severity: critical
      on_sandbox_error:
        action: open_record
        record_type: sentinel_error
        severity: medium

    records:
      regression:
        schema:
          type: regression
          fields:
            - id
            - detected_at
            - schedule_run_id
            - golden_entry_id
            - expected_fingerprint
            - actual_fingerprint
            - diff
            - expected_output_ref
            - actual_output_ref
            - sandbox_ref
            - severity
            - status            # open | triaged | resolved | wontfix
            - owner
          required: [id, detected_at, golden_entry_id, expected_fingerprint, actual_fingerprint, diff, severity, status]
        retention: 180d
        auto_resolve_on: fingerprint_match_resumed   # closes after N clean sweeps
        auto_resolve_after_clean_sweeps: 3

    metrics:
      emit:
        - name: sentinel_score
          type: gauge
          unit: percent
          value: "passed_golden_tasks / total_golden_tasks * 100"
          description: >
            Percentage of golden tasks whose normalized output fingerprint
            matches the stored expectation for this sweep.
          labels:
            - run_id
            - schedule           # hourly
            - sandbox_image
            - agent_version
          emit_every_sweep: true
          emit_to: dashboard
          dashboard:
            panel: "Regression Sentinel"
            widget: time_series
            thresholds:
              healthy_gte: 98
              warning_gte: 90
              critical_lt: 90
            alert_if_below: 98
            annotate_with: [open_regressions, golden_set_size]

        - name: sentinel_golden_total
         