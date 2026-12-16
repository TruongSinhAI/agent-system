# Synthetic Probe Suite

Deterministic, cheap tasks that exercise every registered `task_type` on a fixed schedule, so that regressions in the task registry, worker pool, or backend dependencies surface as probe failures rather than as user-visible errors.

## 1. Overview

- **Suite name:** `default`
- **Tasks:** 12 probes, one or more per registered `task_type`
- **Cadence:** every 30 minutes (`*/30 * * * *`)
- **Command:** `probes run --suite default`
- **History:** appended to `metrics/probe_history.jsonl`
- **Baseline:** captured on demand via `probes baseline --capture`

Probes must be **deterministic** (same input → same expected output, byte-for-byte) and **cheap** (target < 250 ms p95 each; whole suite < 5 s). No probe may touch production data, mutate persistent state, or depend on wall-clock time except through the injected `now` fixture.

## 2. Probe definition format

Probes live in `probes/suites/default.yaml`:

```yaml
suite: default
schedule: "*/30 * * * *"
history: metrics/probe_history.jsonl
baseline: metrics/probe_baseline.json
alert:
  consecutive_failures: 2
  p95_latency_ratio: 2.0
probes:
  - id: echo.string.v1
    task_type: echo
    input: { text: "probe-input-0001" }
    expect: { output: "probe-input-0001" }
    timeout_ms: 2000
```

Each probe records: `id`, `task_type`, `suite`, `started_at`, `duration_ms`, `status` (`pass|fail|error`), `expected`, `actual` (truncated to 512 bytes), and `error` when applicable.

## 3. Probe catalogue (12 probes)

| # | Probe id | task_type | Input | Expected output |
|---|----------|-----------|-------|-----------------|
| 1 | `echo.string.v1` | `echo` | `{"text":"probe-input-0001"}` | `"probe-input-0001"` |
| 2 | `echo.json.v1` | `echo` | `{"json":{"a":1}}` | `{"a":1}` |
| 3 | `hash.sha256.v1` | `hash` | `{"value":"probe"}` | `"2c26b46b68ffc68ff99b453c1d30413413422d706483bfa0f98a5e886266e7ae"` |
| 4 | `sum.ints.v1` | `aggregate` | `{"values":[1,2,3,4,5]}` | `15` |
| 5 | `mean.floats.v1` | `aggregate` | `{"values":[1.0,2.0,3.0]}` | `2.0` |
| 6 | `filter.gt.v1` | `filter` | `{"values":[1,5,10],"gt":4}` | `[5,10]` |
| 7 | `sort.asc.v1` | `sort` | `{"values":[3,1,2]}` | `[1,2,3]` |
| 8 | `template.render.v1` | `template` | `{"tpl":"hi {{name}}","vars":{"name":"probe"}}` | `"hi probe"` |
| 9 | `http.get.mock.v1` | `http` | `{"url":"mock://probe/ok"}` | `{"status":200,"body":"ok"}` |
| 10 | `db.query.mock.v1` | `db` | `{"sql":"mock://select 1"}` | `[{"1":1}]` |
| 11 | `llm.stub.v1` | `llm` | `{"prompt":"probe","model":"stub"}` | `"stub:probe"` |
| 12 | `transform.chain.v1` | `transform` | `{"steps":["trim","upper"],"value":"  p  "}` | `"P"` |

Coverage rule: every value in the registry's `task_types` list must appear in at least one probe. `probes run` fails fast with `UNCOVERED_TASK_TYPE` if the registry grows without a matching probe.

## 4. History recording

`metrics/probe_history.jsonl` is append-only, one JSON object per line:

```json
{"ts":"2024-01-01T00:00:00Z","suite":"default","probe_id":"echo.string.v1","task_type":"echo","status":"pass","duration_ms":12,"expected":"probe-input-0001","actual":"probe-input-0001"}
{"ts":"2024-01-01T00:00:00Z","suite":"default","probe_id":"http.get.mock.v1","task_type":"http","status":"fail","duration_ms":2001,"expected":{"status":200,"body":"ok"},"actual":null,"error":"timeout"}
```

Retention: 30 days. Rotation is size-based (100 MB) with gzip of the oldest segment.

## 5. Baseline capture

```
probes baseline --capture [--suite default] [--out metrics/probe_baseline.json]
```

Runs the suite once (warm-up pass discarded), then records per-probe `p50`, `p95`, and `p99` latency in milliseconds plus the registry snapshot hash. The baseline file is the reference for latency alerting; re-capture is manual and overwrites. If no baseline exists, latency alerts are suppressed and logged as `BASELINE_MISSING`.

## 6. Alerting

Evaluated after each run, over the trailing window of history:

1. **Consecutive failure:** any probe with two or more consecutive `fail`/`error` records fires `PROBE_FAIL_CONSECUTIVE`.
2. **Latency regression:** if a probe's p95 over the last 10 runs exceeds `2.0 × baseline.p95`, fire `PROBE_LATENCY_REGRESSION`.

Both alerts include `probe_id`, `task_type`, observed value, threshold, and the offending history lines. Alerts deduplicate on `probe_id + reason` for 60 minutes.

## 7. CLI

```
probes run --suite default [--probe <id>] [--json] [--fail-on-error]
probes baseline --capture [--suite default]
probes list --suite default
probes history --suite default --since 24h
```

`--fail-on-error` makes the process exit non-zero on any failure, for use in CI smoke gates.