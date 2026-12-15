# Quality-Metrics Layer

Extends the existing task runner with non-binary quality measurement: per-task-type SLOs, a `healthcheck` command that emits `metrics/health.json`, trailing-baseline drift alerts, a single terminal dashboard widget, and a soft-failure/cost telemetry layer with per-signature reporting.

---

## 1. Per-task-type SLOs

SLOs are declared per task type, not globally. Each type gets four budgets: p50 latency, p95 latency, p95 token cost, and max retry count. A task is `in_slo` only when all four hold.

| task_type | p50 latency | p95 latency | p95 token cost | max retries |
|---|---|---|---|---|
| `ingest` | 400 ms | 1.2 s | 2,000 tok | 2 |
| `embed` | 900 ms | 3.0 s | 5,000 tok | 3 |
| `retrieve` | 120 ms | 450 ms | 800 tok | 1 |
| `generate` | 2.5 s | 9.0 s | 12,000 tok | 2 |
| `verify` | 300 ms | 1.0 s | 3,000 tok | 4 |
| `repair` | 1.5 s | 6.0 s | 8,000 tok | 3 |
| `default` | 1.0 s | 4.0 s | 6,000 tok | 2 |

Config (`slo.yaml`):

```yaml
slos:
  generate:
    p50_latency_ms: 2500
    p95_latency_ms: 9000
    p95_token_cost: 12000
    max_retries: 2
  retrieve:
    p50_latency_ms: 120
    p95_latency_ms: 450
    p95_token_cost: 800
    max_retries: 1
default:
  p50_latency_ms: 1000
  p95_latency_ms: 4000
  p95_token_cost: 6000
  max_retries: 2
```

`max_retries` is a hard ceiling: a task that exceeds it is marked `failed_exhausted` and stops rescheduling rather than looping.

---

## 2. `healthcheck` command

```
healthcheck [--window 24h] [--since <ts>] [--out metrics/health.json] [--json]
```

Computes metrics over the trailing window (default `24h`, rolling) from the append-only task log, then writes `metrics/health.json` atomically (write-temp + rename).

### Emitted file: `metrics/health.json`

```json
{
  "schema": "health/v1",
  "generated_at": "2025-01-01T00:00:00Z",
  "window": {"from": "2024-12-31T00:00:00Z", "to": "2025-01-01T00:00:00Z", "hours": 24},
  "totals": {"tasks": 1842, "succeeded": 1791, "failed": 51},
  "success_rate": 0.9723,
  "duration_ms": {"p50": 1180, "p95": 7420, "mean": 1633},
  "cost_per_task": {"mean_tokens": 4210, "p95_tokens": 11150, "mean_usd": 0.0041},
  "retry_rate": 0.0831,
  "knowledge_hit_rate": 0.6412,
  "by_task_type": {
    "generate": {
      "tasks": 402,
      "success_rate": 0.9602,
      "duration_ms": {"p50": 2610, "p95": 8890},
      "cost_per_task": {"mean_tokens": 9800, "p95_tokens": 11900},
      "retry_rate": 0.0945,
      "knowledge_hit_rate": 0.7100,
      "slo": {"ok": true, "violations": []}
    }
  },
  "drift": {
    "baseline_hours": 168,
    "alerts": [
      {
        "task_type": "generate",
        "metric": "p95_duration_ms",
        "value": 8890,
        "baseline": 5600,
        "ratio": 1.5875,
        "threshold": 1.5,
        "severity": "warn"
      }
    ]
  }
}
```

### Metric definitions

- `success_rate` = `succeeded / tasks`, excluding `skipped` and `in_flight`.
- `duration_ms.p50` / `.p95` — percentiles over wall-clock task duration, computed by t-digest over the window; p95 uses linear interpolation between order statistics.
- `cost_per_task` — mean and p95 of prompt+completion tokens per task, plus `mean_usd` derived from the current price table.
- `retry_rate` = `retries_issued / tasks`. A retry is any re-dispatch of the same task id with `attempt > 1`.
- `knowledge_hit_rate` — fraction of tasks where a base knowledge entry was **both injected and used**. "Injected" means ≥1 base entry appeared in the prompt context; "used" means the task's trace cites at least one injected entry id (via `cited_entry_ids`). Entries injected but never cited count against the rate.

```
knowledge_hit_rate = |{t : injected(t) ∧ cited(t)}| / |{t : injected(t)}|
```

If no task in the window had an injection, `knowledge_hit_rate` is `null` (not `0`), and the dashboard renders `n/a`.

### Drift alerts

Trailing 7-day baseline is recomputed hourly and cached at `metrics/baseline.json`. For each task type and the global aggregate:

```
alert if p95_now > 1.5 × p95_baseline_7d
```

`severity` is `warn` at ratio 1.5–2.0, `critical` above 2.0. Alerts are appended to `drift.alerts` and also emitted to stderr so CI can fail on `--strict`.

---

## 3. `status --dashboard`

Renders the same data as a single terminal widget — no second command, no paging.

```
status --dashboard [--watch 5s] [--no-color]
```

```
┌ quality ─────────────────────────── 24h ───────────────────────────┐
│ success  97.2%  ███████████████████░  retry   8.3%                │
│ latency  p50 1.18s   p95 7.42s  ⚠ generate p95 1.59× base         │
│ cost     4.21k tok/task  $0.0041   p95 11.2k tok                  │
│ knowledge hit 64.1%  █████████████░░░░░                          │
│ types    generate ✓  ingest ✓  embed ✓  retrieve ✓  repair ⚠      │
└ metrics/health.json 00:00:03 ago · baseline 7d · [q] quit ────────┘
```

With `--watch`, the widget redraws in place on the interval. Exit code is `0` when no drift alerts and all SLOs pass, `1` otherwise.

---

## 4. Soft-failure and cost telemetry

Success/failure is a coarse signal: a task that succeeds on attempt 4 after 3 retries, or that returns a structurally valid but validator-failing payload, still counts as `succeeded`. This layer records the cost of those near-misses per task and folds them into a `degraded` flag.

### Extended task result schema

Every terminal task result