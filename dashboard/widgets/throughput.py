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

## ThroughputWidget — operator dashboard

Widget: `ThroughputWidget`
Render: `ai-dashboard --widget throughput --panel all`

Three panels, rendered left-to-right in the order below. All three read from the same aggregation call, so the panels cannot disagree about the window.

| Panel | Source | Type | Axis |
|---|---|---|---|
| 1. `tasks_per_hour` | `tasks` grouped by `hour(completed_at)`, 14 days × 24 = 336 buckets | sparkline (primary) | left |
| 2. `duration_histogram` | percentiles of `duration_ms` per `task_type`, from the run log | grouped histogram, 3 bars per type (p50/p95/p99), seconds | right |
| 3. `blind_spots` | `task_type` rows where `count > 0` and `kb_entries = 0` and `verification_runs = 0` | list, sorted by `count` desc | — |

Panel 1 spans the full 14-day window and is ordered oldest-to-newest; hour boundaries are local to the dashboard's configured timezone, and empty hours render as zero rather than being dropped.

Panel 2 groups by `task_type` and renders p50, p95 and p99 as three adjacent bars per type, sharing one seconds axis. Types with fewer than 20 runs in the window are rendered with a hollow bar and an `n<20` marker, since the upper percentiles are not meaningful at that sample size.

Panel 3 is the blind-spot list: a `task_type` appears only when it has at least one completed task in the window, no `knowledge_base` row referencing it, and no verification run recorded against it. Each row shows `task_type`, `count`, and the two zero counts as literal `0` so the absence is visible rather than blank. An empty list renders as `no blind spots in window`.

## Aggregation endpoint — `GET /api/metrics`

Backs all three panels:

```
GET /api/metrics?group_by=task_type&window=14d
```

| Parameter | Values | Default |
|---|---|---|
| `group_by` | `task_type` | `task_type` |
| `window` | `14d` (also accepts `24h`, `7d`) | `14d` |

Percentiles are computed from the run log, not from the `tasks` table: `duration_ms` is read per run, runs are grouped by `task_type`, and p50/p95/p99 are taken over each group's sorted durations. `kb_entries` and `verification_runs` are counted per `task_type` over the same window and joined onto the group.

```json
{
  "window": { "days": 14, "hours": 336 },
  "group_by": "task_type",
  "tasks_per_hour": [0],
  "task_types": [
    {
      "task_type": "",
      "count": 0,
      "duration": { "p50": 0.0, "p95": 0.0, "p99": 0.0, "unit": "seconds", "n": 0 },
      "kb_entries": 0,
      "verification_runs": 0
    }
  ],
  "blind_spots": [
    { "task_type": "", "count": 0, "kb_entries": 0, "verification_runs": 0 }
  ]
}
```

`tasks_per_hour` is ordered oldest-to-newest, 336 entries. `task_types` is ordered by `count` desc. `blind_spots` is derived server-side from `task_types` using the same filter as panel 3, so the panel and the payload always agree.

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

`tasks_per_hour` is