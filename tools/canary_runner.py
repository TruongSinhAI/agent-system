```yaml
# canaries.yaml — deterministic, low-cost capability probes for the platform.
# Every task must be side-effect free, seeded, and reproducible so that a
# failure means the platform changed, not the world.
version: 1
name: platform-canary-suite
description: >
  Continuous verification of core capabilities (file IO, HTTP fetch, parsing,
  tool dispatch, long-running jobs). Executed by the scheduler every 15 minutes,
  manually via `canary run [--report]`, and surfaced on the ops dashboard.

defaults:
  timeout_s: 20
  retries: 0                 # canaries must fail fast and loudly
  runner: isolated           # ephemeral sandbox, no shared state
  network: allowlist         # only hosts declared under `network.allowlist`
  seed: 1337                 # deterministic RNG for any generated fixture
  budget:
    max_duration_ms: 5000
    max_cpu_ms: 2000
    max_rss_mb: 128
  on_failure:
    continue_suite: true     # run all canaries, report the whole picture
    notify: [ops-oncall]

network:
  allowlist:
    - host: fixtures.internal
      path_prefix: /canary/
    - host: 127.0.0.1
      port: 8799            # local echo server started by the runner

golden:
  path: fixtures/canary_golden.json
  schema: fixtures/canary_golden.schema.json
  strategy: strict           # exact match unless a field is listed in `ignore`
  ignore:
    - "$.duration_ms"
    - "$.timestamp"
    - "$.run_id"
    - "$.host"
  refresh_command: canary snapshot --write   # manual, requires review

metrics:
  history_db: metrics/canary_history.db
  engine: sqlite
  retention_days: 30
  write_batch: true
  labels: [suite, capability, task, runner, version]

scheduler:
  - id: canary-suite-every-15m
    job: canary run
    cron: "*/15 * * * *"
    timezone: UTC
    concurrency_policy: forbid_overlapping
    timeout_s: 300
    grace_period_s: 30
    retry:
      max_attempts: 1
    priority: low            # never starve production traffic
    resource_class: shared-small
    report:
      emit: true
      channels: [metrics, dashboard]
    alerts:
      - name: canary-failure
        when: "pass_rate_15m < 1.0"
        severity: warning
      - name: canary-flap
        when: "flips_in_1h >= 2"
        severity: warning
      - name: canary-latency-regression
        when: "p95_latency_ms > 2.0 * baseline_p95_latency_ms for 30m"
        severity: warning
      - name: canary-suite-stale
        when: "last_successful_run_age > 45m"
        severity: critical

cli:
  run:
    command: canary run
    description: Execute the canary suite and diff results against the golden snapshot.
    flags:
      - name: report
        short: r
        type: bool
        default: false
        description: >
          Emit a full human-readable report (per-capability pass/fail, golden diff,
          duration table) in addition to writing metrics/canary_history.db.
      - name: suite
        type: string
        default: default
        description: Named suite to run (subset of tasks).
      - name: filter
        type: string
        description: Capability or task-id filter, e.g. --filter http.
      - name: update-golden
        type: bool
        default: false
        description: Overwrite the golden snapshot with this run's output.
      - name: json
        type: bool
        default: false
        description: Machine-readable output on stdout.
    exit_codes:
      success: 0
      canary_failure: 3
      harness_error: 4
  status:
    command: canary status
    description: Summarize recent canary health for humans and the dashboard.
    flags:
      - name: window
        type: duration
        default: 24h
      - name: json
        type: bool
        default: false
        description: Stable JSON payload consumed by the dashboard widget.
  snapshot:
    command: canary snapshot
    description: Regenerate the golden snapshot (requires --write and review).

dashboard:
  widget:
    id: canary-status
    title: Canary Health
    source: canary status --json --window 24h
    refresh_interval_s: 60
    layout: { col_span: 4, row_span: 1 }
    panels:
      - type: sparkline
        title: 24h pass rate
        metric: pass_rate
        window: 24h
        granularity: 15m
        thresholds:
          green: ">= 0.99"
          amber: ">= 0.90"
          red: "< 0.90"
      - type: table
        title: Latency by capability
        columns:
          - { key: capability, label: Capability }
          - { key: pass_rate_24h, label: Pass 24h, format: percent }
          - { key: mean_latency_ms, label: Mean ms, format: number, aggregate: mean }
          - { key: p95_latency_ms, label: p95 ms, format: number, aggregate: p95 }
          - { key: runs_24h, label: Runs }
          - { key: last_run, label: Last run, format: relative_time }
        sort: { by: p95_latency_ms, dir: desc }
      - type: stat
        title: Last failure
        metric: last_failure_age
        format: relative_time

# ---------------------------------------------------------------------------
# Capabilities under test
# ---------------------------------------------------------------------------
capabilities:
  - id: file_io
    label: File IO
  - id: http_fetch
    label: HTTP Fetch
  - id: parse
    label: Parse
  - id: tool_dispatch
    label: Tool Dispatch
  - id: long_running_job
    label: Long-Running Job

tasks:
  # ---- file IO ------------------------------------------------------------
  - id: fileio.write-read-roundtrip
    capability: file_io
    title: Write and read back a small file
    cost: low
    steps:
      - action: fs.write
        path: "{{sandbox}}/canary.txt"
        content: "canary-{{seed}}-0123456789"
        encoding: utf-8
      - action: fs.read
        path: "{{sandbox}}/canary.txt"
    assert:
      - equals: { actual: "$.steps[1].content", expected: "canary-1337-0123456789" }
      - equals: { actual: "$.steps[1].bytes", expected: 23 }

  - id: fileio.append-and-stat
    capability: file_io
    title: Append a line and verify size/metadata
    cost: low
    depends_on: [fileio.write-read-roundtrip]
    steps:
      - action: fs.append
        path: "{{sandbox}}/canary.txt"
        content: "\nline-2"
      - action: fs.stat
        path: "{{sandbox}}/canary.txt"
    assert:
      - equals: { actual: "$.steps[1].size", expected: 30 }
      - gt: { actual: "$.steps[1].mtime", expected: "$.steps[0].mtime" }

  - id: fileio.list-and-glob
    capability: file_io
    title: Deterministic directory listing
    cost: low
