```yaml
# Background agent: RegressionSentinel
# Purpose: hourly guard against behavioral regressions by replaying a fixed
# golden set of 20-30 representative historical tasks (auto-sampled from
# high-frequency clusters) against the current build in a sandbox, then
# diffing output fingerprints, latency, and token usage against a stored
# baseline in `baselines/golden.json`. Drift is reported as a
# `sentinel status` table and alerted on when any task exceeds the
# configurable regression thresholds.

background_agents:
  RegressionSentinel:
    description: >
      Hourly sentinel that replays a fixed golden set of 20-30 representative
      historical tasks, auto-sampled from high-frequency clusters, against the
      current build, fingerprints their outputs, and diffs output hash,
      latency, and token usage against the stored baseline in
      `baselines/golden.json`. Emits a `sentinel_score` metric (percentage of
      golden tasks passing) and opens `regression` alerts on drift.

    enabled: true
    kind: background
    concurrency: 1            # never run two sweeps at once
    timeout: 10m
    retries: 1
    retry_backoff: exponential
    idempotency_key: "regression-sentinel:{{ run.scheduled_for }}"

    schedule:
      type: cron
      cron: "0 * * * *"       # hourly, on the hour
      timezone: UTC
      jitter: 30s             # spread load across instances
      catch_up: false         # skip missed runs rather than stampede
      pause_on_failure_threshold: 6   # consecutive failed sweeps pause the agent

    runtime:
      target: current_build
      build_ref: "{{ run.git_sha }}"
      sandbox:
        enabled: true
        image: "registry.internal/agent-sandbox:latest"
        network: deny-all     # golden re-execution must not reach the network
        fs: ephemeral
        cpu: "2"
        memory: 4Gi
        ttl_after_run: 5m
        seed: deterministic
        pin_dependencies: true
        lockfile: "requirements.lock"

    golden_set:
      source: historical_completions
      store: golden_set/
      index: golden_set/index.jsonl
      target_size:
        min: 20
        max: 30
      sampling:
        mode: auto            # auto-sampled from high-frequency clusters
        cluster_by: task_canonical_hash
        min_cluster_frequency: 5
        window: 30d
        stratify_by: [domain, tool_path, output_shape]
        max_per_cluster: 3
        max_per_domain: 6
      refresh:
        mode: additive           # never silently shrink the set
        cadence: daily
        promote_on:
          consecutive_passes: 24   # ~24 hourly sweeps clean
          cluster_frequency_gte: 10
        retire_on:
          consecutive_failures: 12
          requires_human_review: true
      entries:
        - id: string            # stable, immutable across refreshes
          canonical_task: object
          cluster_id: string
          expected_output_fingerprint: string
          expected_output_artifact: string   # path to stored normalized output
          expected_latency_p95_ms: integer
          expected_tokens: integer
          tags: [string]
          added_at: timestamp
          added_from: "historical:<completion_id>"

    baseline:
      store: baselines/golden.json
      format: json
      tag_with_git_sha: true
      git_sha_source: current_build_commit
      tag_format: "{{ run.git_sha }}"
      include:
        - output_fingerprint
        - output_schema
        - latency_p50_ms
        - latency_p95_ms
        - latency_p99_ms
        - tokens_in
        - tokens_out
        - success
      trailing_window: 7d        # trailing 7-day mean used for latency drift
      write_on: [promotion, scheduled_refresh]
      retain_history: 168        # hourly snapshots kept per golden entry
      commit_if_changed: true
      commit_message: "chore(regression): update baseline for {{ run.git_sha }}"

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
            - '\b(?:[0-9a-f]{1,4}:){7}[0-9a-f]{1,4}\b'
          replacement: "<ID>"
        redact:
          patterns:
            - '(?i)(api[_-]?key|token|secret)\s*[:=]\s*\S+'
          replacement: "<REDACTED>"

    thresholds:
      output_hash_mismatch: fail          # any output hash change alerts
      success_rate_min: 1.0               # success must not drop below 100%
      latency_p95_rise_over_trailing_mean: 0.25   # >25% over trailing 7-day mean
      token_rise_over_trailing_mean: 0.25
      alert_severity: high
      alert_dedupe_window: 1h

    alerting:
      on:
        - output_hash_changed
        - success_rate_below: 1.0
        - latency_p95_rise_gt: 0.25
      channel: "#regression-sentinel"
      record_type: regression
      include_diff: true
      escalate_after: 3                   # consecutive alerts on same entry

    reporting:
      status_command: "sentinel status"
      status_fields:
        - golden_set_size
        - last_run
        - sentinel_score
        - failures
        - latency_p95_delta
        - token_delta
      dashboard:
        tile: regression_sentinel
        panel: "Regression Sentinel"
        refresh: 1m
        metrics:
          - sentinel_score
          - golden_tasks_failed
          - latency_p95_delta_pct
          - token_delta_pct

  regression-sentinel:
    description: >
      Hourly telemetry sentinel over the trailing 1-hour window of live task
      traffic. Groups observed runs by `task_type` and alerts when the success
      rate drops below 99.5%, when p95 latency exceeds 2x the 7-day baseline
      for any task_type, or when `retry_count > 0` appears on a task_type whose
      historical retry rate is 0%. Alerts are appended to
      `logs/sentinel.jsonl` and a summary containing the 3 offending trace IDs
      is posted to the ops channel.

    enabled: true
    kind: background
    concurrency: 1
    timeout: 5m
    retries: 2
    retry_backoff: exponential
    idempotency_key: "regression-sentinel:telemetry:{{ run.window_start }}"

    schedule:
      type: cron
      cron: "0 * * * *"       # hourly, on the hour
      timezone: UTC
      jitter: 15s
      catch_up: false
      window:
        type: trailing
        size: 1h              # evaluate only the trailing 1-hour window
        align_to: run.scheduled_for

    runtime:
      target: current_build
      build_ref: "{{ run.git_sha }}"
      data_source: telemetry/tasks
      group_by: task_type
      read_only: true

    baselines:
      latency_p95:
        store: baselines/latency_p95_by_task_type.json
       