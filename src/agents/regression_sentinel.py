```yaml
# Background agent: RegressionSentinel
# Purpose: nightly guard against behavioral regressions by re-executing a
# fixed golden set of 20-40 representative historical tasks against the current
# build in a sandbox, then diffing normalized output, duration, tool-call counts,
# and cost against a stored, git-SHA-tagged baseline. Drift is reported as a
# `sysctl regression --report` table and alerted on when any task exceeds the
# configurable regression thresholds.

background_agents:
  RegressionSentinel:
    description: >
      Nightly sentinel that re-runs a fixed golden set of representative
      historical tasks against the current build, fingerprints their outputs,
      and diffs output, duration, tool-call counts, and cost against the stored
      baseline. Emits a `sentinel_score` metric (percentage of golden tasks
      passing) and opens `regression` records on drift.

    enabled: true
    kind: background
    concurrency: 1            # never run two sweeps at once
    timeout: 30m
    retries: 1
    retry_backoff: exponential
    idempotency_key: "regression-sentinel:{{ run.scheduled_for }}"

    schedule:
      type: cron
      cron: "0 3 * * *"       # nightly, off-peak
      timezone: UTC
      jitter: 120s            # spread load across instances
      catch_up: false         # skip missed runs rather than stampede
      pause_on_failure_threshold: 3   # consecutive failed sweeps pause the agent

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
        ttl_after_run: 15m
        seed: deterministic
        pin_dependencies: true
        lockfile: "requirements.lock"

    golden_set:
      source: historical_completions
      store: golden_set/
      index: golden_set/index.jsonl
      target_size:
        min: 20
        max: 40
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
          consecutive_passes: 30   # ~30 nightly sweeps clean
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

    baseline:
      store: data/regression/baseline.json
      format: json
      tag_with_git_sha: true
      git_sha_source: current_build_commit
      tag_format: "{{ run.git_sha }}"
      include:
        - output_fingerprint
        - output_schema
        - duration_p50
        - duration_p95
        - duration_p99
        - tool_call_count
        - cost_usd
      write_on: [promotion, scheduled_refresh]
      retain_history: 20        # tagged snapshots kept per golden entry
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
            - '\b(?: