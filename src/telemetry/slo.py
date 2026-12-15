# Telemetry Layer Specification — Multi-Dimensional Task Observability

## 1. Rationale

A 100% success rate is a weak signal on its own: it says nothing about latency, cost, tool churn, or retry pressure, and it is insensitive to regressions that stay within the "success" bucket. This layer instruments four orthogonal per-task dimensions, aggregates them per `intent_class` over rolling windows, binds them to explicit SLOs, and surfaces the result in a dedicated dashboard widget.

---

## 2. Per-Task Instrumentation

Every task execution emits exactly one `task_telemetry` event at completion (or at terminal failure).

| Field | Type | Unit | Description |
|---|---|---|---|
| `task_id` | uuid | — | Unique task identifier |
| `intent_class` | string | — | Canonical intent taxonomy key (e.g. `code_edit`, `search`, `summarize`, `multi_tool_chain`) |
| `task_shape` | string | — | Structural signature: ordered tool-call arity + depth, e.g. `read:1→edit:3→test:1` |
| `duration_ms` | int64 | ms | Wall-clock from task accept to terminal state, inclusive of retries |
| `token_cost` | int64 | tokens | Prompt + completion + tool-result tokens billed to the task |
| `tool_call_count` | int | count | Total tool invocations, including failed and retried ones |
| `retry_count` | int | count | Re-executions of the same logical step; excludes first attempt |
| `outcome` | enum | — | `success` \| `failure` \| `timeout` \| `cancelled` |
| `started_at` | ts | — | ISO-8601 UTC |
| `window_tags` | string[] | — | Denormalized tenant/region/model tags for slice queries |

Instrumentation points:
- `duration_ms` — measured at the task scheduler boundary, not inside the model loop.
- `token_cost` — accumulated by the token meter; tool-result payloads counted at ingestion, not truncation.
- `tool_call_count` — incremented in the tool dispatcher, so a dispatcher-level retry still counts once per actual invocation.
- `retry_count` — incremented by the retry policy before backoff sleep; a step that exhausts retries records its final count.

---

## 3. Aggregation

Rolling windows are maintained per `intent_class`, per metric, as t-digest sketches (for quantiles) plus counters (for totals).

- **Window A:** rolling 24h, 1-minute resolution buckets.
- **Window B:** rolling 7d, 1-hour resolution buckets.

Quantiles computed per window per `intent_class`: `p50`, `p95`, `p99` for `duration_ms`, `token_cost`, `tool_call_count`, `retry_count`.

Derived per-class per-window:
- `sample_count`
- `mean_duration_ms`, `mean_token_cost`
- `breach_flag` (see §4)

Windows are materialized every bucket roll and are queryable as `telemetry.quantiles(intent_class, window, metric)`.

---

## 4. SLOs and `slo_breach`

SLOs are expressed as p95 ceilings per `intent_class`. Defaults:

| SLO | Threshold | Scope |
|---|---|---|
| `slo.p95_duration_ms` | `< 8000` | all `intent_class` |
| `slo.p95_token_cost` | `< 2000` | all `intent_class` |
| `slo.p95_tool_call_count` | `< 12` | `multi_tool_chain` |
| `slo.p95_retry_count` | `< 2` | all `intent_class` |

Per-class overrides may tighten any threshold; they may not loosen below the default without a recorded waiver.

An SLO is evaluated on **window close**. A breach fires when the window's p95 exceeds the ceiling **and** `sample_count >= 200` (guard against low-volume noise).

Emitted event:

```json
{
  "event": "slo_breach",
  "intent_class": "multi_tool_chain",
  "slo": "slo.p95_duration_ms",
  "window": "24h",
  "observed": 11420,
  "threshold": 8000,
  "sample_count": 4821,
  "window_start": "2024-05-01T00:00:00Z",
  "window_end": "2024-05-02T00:00:00Z",
  "severity": "warning"
}
```

`severity` is `warning` when observed ≤ 1.5× threshold, `critical` above. Consecutive breaches on the same `(intent_class, slo, window)` collapse into one open breach record with an incremented `breach_count` and updated `observed`; the record closes when a subsequent window passes.

---

## 5. Dashboard Widget — `telemetry.grid`

New widget id: `dashboard.telemetry_grid`.

### 5.1 Sparkline grid
- Rows: one per `intent_class`, ordered by breach count descending, then by p95 duration descending.
- Columns: two — **p95 latency (ms)** and **p95 cost (tokens)**.
- Each cell renders a 7-day sparkline of daily p95 values from Window B, with the SLO ceiling drawn as a dashed horizontal rule.
- **Breach highlighting:** any day whose p95 exceeds the ceiling renders its point and the enclosing segment in the breach color; cells with an open breach record get a filled background tint and a `⚠` marker in the row label.
- Hover tooltip: date, p50/p95/p99, `sample_count`, threshold, and delta vs. threshold.
- Window toggle: `24h` / `7d`. Default `7d`.

### 5.2 Top 5 slowest recurring task shapes
Table directly beneath the grid, columns:

| Column | Content |
|---|---|
| `rank` | 1–5 |
| `task_shape` | Structural signature |
| `intent_class` | Owning class |
| `occurrences_7d` | Count of executions in Window B |
| `p95_duration_ms` | Quantile over those executions |
| `p95_token_cost` | Quantile over those executions |
| `avg_retry_count` | Mean retries |
| `trend` | 7-day delta arrow vs. prior 7d |

Selection rule: rank by `p95_duration_ms` among shapes with `occurrences_7d >= 10`, so the table reflects *recurring* shapes rather than one-off outliers. Rows link into the filtered task list for that `task_shape`.

### 5.3 Refresh and export
- Grid refreshes on window roll (hourly for `7d`, per-minute for `24h`).
- Widget exports the underlying series as CSV and the open breach records as JSON.