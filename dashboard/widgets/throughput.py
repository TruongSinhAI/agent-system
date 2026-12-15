# Throughput & Knowledge Growth

Widget: `throughput`
Render: `ai-dashboard --widget throughput`

## Series

7-day rolling window, one point per day.

| Series | Source | Type | Axis |
|---|---|---|---|
| `tasks_per_day` | `tasks` grouped by `date(completed_at)` | sparkline (primary) | left |
| `kb_entries` | `knowledge_base` grouped by `date(created_at)` | sparkline (secondary, overlaid) | right |

Both series share the same 7-day x-axis so growth in `knowledge_base.entries` can be read directly against task volume.

## Render — throughput widget

```
ai-dashboard --widget throughput
```

Layers, in draw order:

| Layer | Source | Type | Axis |
|---|---|---|---|
| `tasks_per_hour` | `tasks` grouped by `hour(completed_at)`, 24 buckets | sparkline (primary) | left |
| `latency_p50` / `latency_p95` / `latency_p99` | percentiles of `duration_ms` over the same 24h window | 3 overlaid lines, seconds | right |
| `success` vs `verified_success` | `tasks.status` per hour, as a share of that hour's tasks | filled area overlay behind the sparkline | left (share) |
| `kb_entries_per_day` | `knowledge_base` grouped by `date(created_at)` | line, entries/day | right (entries/day) |

The right axis is dual-scaled: latency in seconds for the percentile lines, entries/day for the knowledge-base growth line, with each series labelled in its own tick colour. The success overlay is drawn as two stacked areas — `verified_success` inside `success` — so the gap between the two reads as unverified completions.

## Table — top 5 task signatures by volume

Grouped by `signature`, ordered by `count` desc, limit 5.

| Column | Definition |
|---|---|
| `signature` | normalized task signature |
| `count` | number of tasks with that signature in window |
| `p95_duration` | 95th percentile of `duration_ms`, rendered in seconds |
| `has_kb_entry` | true if any `knowledge_base` row references the signature; rendered as a link to the entry when present, `—` otherwise |

## Coverage figure

```
coverage = count(distinct signature with a knowledge_base entry)
           / count(distinct signature)
```

Computed over the full task set, not just the top 5 shown in the table. Rendered as a percentage next to the widget title, with the raw numerator/denominator in the tooltip.

## JSON — `/metrics/summary`

The same data the widget renders is exposed for external scraping at `GET /metrics/summary`:

```json
{
  "window": { "hours": 24, "days": 7 },
  "tasks_per_hour": [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
  "latency": { "p50": 0.0, "p95": 0.0, "p99": 0.0, "unit": "seconds" },
  "success": { "count": 0, "verified": 0, "share": 0.0 },
  "kb_entries_per_day": [0, 0, 0, 0, 0, 0, 0],
  "coverage": { "numerator": 0, "denominator": 0, "pct": 0.0 },
  "top_signatures": [
    { "signature": "", "count": 0, "p95_duration": 0.0, "has_kb_entry": false }
  ]
}
```

`tasks_per_hour` is ordered oldest-to-newest, 24 entries. `kb_entries_per_day` is ordered oldest-to-newest, 7 entries. Latency values are seconds; `top_signatures` is limited to 5.

## Render

```
ai-dashboard --widget throughput
```