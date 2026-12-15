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