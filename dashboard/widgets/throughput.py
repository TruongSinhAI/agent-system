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

## Render

```
ai-dashboard --widget throughput
```