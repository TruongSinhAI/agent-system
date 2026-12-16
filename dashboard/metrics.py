# `metrics` — Dashboard Widget

## Purpose

Replace the single binary success-rate tile with a multi-series operations panel. Success rate alone is a threshold signal; it cannot distinguish "100% of a lightly-instrumented fleet succeeded" from "100% of a fully-instrumented fleet succeeded at stable latency and cost." Every panel below therefore ships with a **telemetry coverage** denominator rendered in the same visual weight as the headline number.

## Widget layout

```
┌─ metrics ────────────────────────────────────────────────────────────────┐
│  TASKS 24h: 1,284   SUCCESS 100.0%   TELEMETRY COVERAGE 71.3% (916/1284) │
│                                                                          │
│  p50 / p95 DURATION BY task_type          TOKEN COST BY task_type        │
│  extract      p50 4.1s   p95 22.8s        extract    $0.0041 / task      │
│  summarize    p50 1.9s   p95  9.4s        summarize  $0.0018 / task      │
│  route        p50 0.3s   p95  2.1s        route      $0.0009 / task      │
│  repair       p50 11.7s  p95 64.2s        repair     $0.0312 / task      │
│                                                                          │
│  RETRY RATE 4.8% (62/1284)     TOOL-CALL FAN-OUT p50 3 / p95 17          │
│                                                                          │
│  7-DAY SPARKLINES                                                     │
│  success%      ▁▂▃▃▂▃▅  100.0                                          │
│  coverage%     ▅▅▄▃▃▂▂   71.3   ← falls as success% rises               │
│  p95 repair    ▁▁▂▂▄▃▆  64.2s                                          │
│  cost/task     ▂▂▁▁▁▂▃ $0.0041                                         │
│  retry%        ▃▂▂▁▁▂▁  4.8                                            │
│  fan-out p95   ▁▂▂▃▃▄▅   17                                            │
└──────────────────────────────────────────────────────────────────────────┘
```

## Series definitions

All series are computed over the selected window, grouped by `task_type`, and emitted as `{ts, value, n}` triples so the sparkline can render sample count alongside value.

| id | metric | aggregation | unit | notes |
|---|---|---|---|---|
| `duration.p50` | `task.duration_ms` | p50 per `task_type` | ms | excludes tasks with no `started_at` |
| `duration.p95` | `task.duration_ms` | p95 per `task_type` | ms | same denominator as p50 |
| `cost.per_task` | `task.token_cost_usd` | mean per `task_type` | USD | sum of input+output priced per model |
| `cost.total` | `task.token_cost_usd` | sum per `task_type` | USD | shown on hover only |
| `retry.rate` | `task.attempt_index > 0` | count / tasks | ratio | retry, not re-run of a new task |
| `fanout.p50` | `count(task.tool_calls)` | p50 | calls | tool-call fan-out |
| `fanout.p95` | `count(task.tool_calls)` | p95 | calls | |
| `success.rate` | `task.status == 'success'` | count / tasks | ratio | legacy tile, retained |
| `telemetry.coverage` | see below | count / tasks | ratio | **always rendered** |

## Telemetry coverage

A task counts as **fully instrumented** only if all four are present and internally consistent:

1. `started_at` and `finished_at` non-null, with `finished_at >= started_at`
2. `token_cost_usd` non-null and `>= 0`
3. `tool_calls` array present (empty array is valid; `null` is not)
4. `attempt_index` present

```
coverage = fully_instrumented_tasks / total_tasks
```

Rendered as a first-class line in the header, never as a tooltip or footnote:

```
TELEMETRY COVERAGE 71.3% (916/1284)   uninstrumented: 368
```

Rules:

- The coverage figure is displayed at the same font size and colour weight as `SUCCESS`.
- When `coverage < 95.0%`, the success-rate value is annotated `n=916` and the tile border turns amber.
- When `coverage < 50.0%`, the success-rate value is rendered grey with the suffix `partial` and the panel shows: `success rate covers 71.3% of tasks — treat as indicative, not complete`.
- Coverage is reported per `task_type` on drill-down, so a single well-instrumented type cannot mask a silent one.

## Sparklines

One 7-day sparkline per series id, daily buckets, last 7 complete days plus the current partial day marked with a hollow terminal point. Each sparkline carries its current value as a trailing label and its window min/max on hover. The `telemetry.coverage` sparkline is mandatory and is placed directly beneath `success.rate` so the two are read together — the common failure mode is coverage decaying while success rate stays pinned at 100.0%.

## Acceptance criteria

- No panel renders a percentage without its `n` denominator visible.
- `SUCCESS 100.0%` and `TELEMETRY COVERAGE 100.0%` are separately visible; neither is derived from the other.
- Percentiles use the selected window's full task set, not only successful tasks; a separate `duration.p95.failed` series appears when failures exist.
- Sparklines survive a window change from 24h to 7d without re-bucketing artifacts.
- Coverage below threshold degrades the success tile's presentation, not its number.