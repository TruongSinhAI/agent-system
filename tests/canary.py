```yaml
# tests/canaries.yaml
# Proactive canary suite.  One entry per real task_type observed in traces.
# Each canary is executed by `python -m tests.canary --env=staging`; the run
# appends one telemetry-shaped record per canary to metrics/canary_log.jsonl
# and exits non-zero if any canary fails or if p95 latency exceeds 1.5x the
# 7-day baseline for that canary.
version: 2
envs:
  staging:
    p95_factor: 1.5
    baseline_window_days: 7
  production:
    p95_factor: 1.5
    baseline_window_days: 7
canaries:
  - id: extract.json.basic
    task_type: extract
    spec:
      source: fixtures/extract/invoice_001.json
      mode: json
    expect:
      status: ok
      exit_code: 0
      output_hash: 8f31c0a4d2b79e15
      latency_ms_max: 900
    baseline_p95_ms: 410
  - id: extract.csv.malformed
    task_type: extract
    spec:
      source: fixtures/extract/ledger_broken.csv
      mode: csv
      tolerate_malformed: true
    expect:
      status: ok
      exit_code: 0
      contains: "row=17"
      latency_ms_max: 1200
    baseline_p95_ms: 620
  - id: transform.normalize_dates
    task_type: transform
    spec:
      source: fixtures/transform/dates_mixed.yaml
      op: normalize_dates
      tz: UTC
    expect:
      status: ok
      exit_code: 0
      output_hash: 1b7e5c9a0f4d2e83
      latency_ms_max: 700
    baseline_p95_ms: 300
  - id: transform.enrich_geo
    task_type: enrich
    spec:
      source: fixtures/enrich/orders_200.jsonl
      op: enrich_geo
      cache: local
    expect:
      status: ok
      exit_code: 0
      output_hash: c40a91ff7b2e6d18
      latency_ms_max: 2500
    baseline_p95_ms: 1180
  - id: dedupe.exact_and_fuzzy
    task_type: dedupe
    spec:
      source: fixtures/dedupe/customers.jsonl
      threshold: 0.92
      fuzzy: true
    expect:
      status: ok
      exit_code: 0
      output_hash: 5d2f8b6c1a9e0473
      latency_ms_max: 1500
    baseline_p95_ms: 740
  - id: route.by_priority
    task_type: route
    spec:
      source: fixtures/route/tickets.jsonl
      policy: priority_v3
    expect:
      status: ok
      exit_code: 0
      output_hash: 9a6c3e0d75b14f22
      latency_ms_max: 500
    baseline_p95_ms: 210
  - id: aggregate.hourly_rollup
    task_type: aggregate
    spec:
      source: fixtures/aggregate/events.jsonl
      window: 1h
      group_by: [region, service]
    expect:
      status: ok
      exit_code: 0
      output_hash: 2e8d47c1b90a5f63
      latency_ms_max: 3000
    baseline_p95_ms: 1450
  - id: validate.schema_strict
    task_type: validate
    spec:
      source: fixtures/validate/payloads.jsonl
      schema: schemas/event.v4.json
      strict: true
    expect:
      status: ok
      exit_code: 0
      output_hash: 7c1b95e3a0d8426f
      latency_ms_max: 800
    baseline_p95_ms:

# ---------------------------------------------------------------------------
# Canary self-test suite.  Deterministic, side-effect-scoped probes that
# exercise the runtime primitives (file IO, shell exec, KB lookup, tool
# timeout, malformed-input handling) rather than a real task_type.  Run by
# `sysctl canary` on a 15-minute cron; every case asserts an exact expected
# output and a latency ceiling.  Any failure appends a record to
# logs/canary.log and raises a notification.
# ---------------------------------------------------------------------------
self_test:
  runner: sysctl canary
  cron: "*/15 * * * *"
  timezone: UTC
  log: logs/canary.log
  log_format: jsonl
  notify:
    on_failure: true
    channels: [pagerduty, slack:#canaries]
    cooldown_seconds: 900
    escalate_after_consecutive_failures: 3
  on_success:
    append_log: true
  cases:
    - id: st.file_read.small
      kind: file_read
      spec:
        path: fixtures/selftest/hello.txt
        encoding: utf-8
      expect:
        output: "hello canary\n"
        exit_code: 0
        latency_ms_max: 120
    - id: st.file_read.missing
      kind: file_read
      spec:
        path: fixtures/selftest/does_not_exist.txt
        missing_ok: true
      expect:
        output: "ENOENT"
        exit_code: 0
        latency_ms_max: 120
    - id: st.file_write.roundtrip
      kind: file_write
      spec:
        path: tmp/selftest/roundtrip.txt
        content: "roundtrip-42"
        read_back: true
      expect:
        output: "roundtrip-42"
        exit_code: 0
        latency_ms_max: 200
    - id: st.file_write.append_ordered
      kind: file_write
      spec:
        path: tmp/selftest/append.log
        mode: append
        lines: ["a", "b", "c"]
        read_back: true
      expect:
        output: "a\nb\nc\n"
        exit_code: 0
        latency_ms_max: 200
    - id: st.shell.exec.echo
      kind: shell_exec
      spec:
        command: "printf 'ok\\n'"
        shell: /bin/sh
      expect:
        output: "ok\n"
        exit_code: 0
        latency_ms_max: 300
    - id: st.shell.exec.nonzero
      kind: shell_exec
      spec:
        command: "exit 7"
        shell: /bin/sh
        capture_exit_code: true
      expect:
        output: ""
        exit_code: 7
        latency_ms_max: 300
    - id: st.shell.exec.stderr_capture
      kind: shell_exec
      spec:
        command: "printf 'warn\\n' >&2"
        shell: /bin/sh
        capture_stderr: true
      expect:
        output: "warn\n"
        exit_code: 0
        latency_ms_max: 300
    - id: st.kb.lookup.hit
      kind: kb_lookup
      spec:
        collection: selftest
        query: "canary probe"
        top_k: 1
      expect:
        output: "doc:selftest:0001"
        exit_code: 0
       