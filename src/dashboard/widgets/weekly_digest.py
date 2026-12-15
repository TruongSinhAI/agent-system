# `report digest --week`

Weekly digest command. Renders a four-panel weekly widget as markdown and emits a parallel JSON payload for the dashboard.

## Usage

```
report digest --week [<iso-week>] [--tz <iana-tz>] [--out <path>] [--json <path>]
```

- `--week` selects the ISO week to summarize. Omitted means the most recently completed week.
- `--tz` defaults to the repository's configured reporting timezone; all day boundaries are computed in it.
- `--out` / `--json` write the markdown and JSON payloads to files instead of stdout.

Exit codes: `0` success, `1` report failure (see *KB utilization warning*), `2` usage or data error.

## Panels

### 1. Throughput trend

- Daily task count for the seven days of the week, ordered Monday through Sunday.
- A 7-day sparkline rendered from the bucket sequence using the ramp `▁▂▃▄▅▆▇█`.
- Week total, daily mean, and the peak day.
- Days with zero tasks are rendered as `▁` and are not omitted, so gaps stay visible.

### 2. Near-miss and latency p95 trend

- Near-miss count per day, with the week total and the near-miss rate (near-misses / tasks).
- Latency p95 per day, in milliseconds, plus the week p95 computed over the pooled distribution rather than averaged from dailies.
- Both series are trended against the prior week; a delta of more than 50% in either direction is annotated inline.

### 3. KB growth

- Entries added during the week, and the net entry count at week end.
- `kb_hit_rate` for the week: KB-backed answers over all answers.
- Top 5 most-retrieved entries, each with its retrieval count, the tasks that pulled it, and its last-retrieved timestamp.

### 4. Top task patterns

- Top 5 task patterns by volume.
- For each pattern: occurrence count, its preferred tool chain (the modal tool sequence observed for that pattern), and median latency.
- Tool chains are rendered as `a → b → c`. Patterns whose tool chain is not modal (no sequence above 40% of occurrences) are marked `mixed`.

## Output

Markdown is written to stdout (or `--out`) with one `##` section per panel, in panel order 1–4. The JSON payload is written to `--json`, or to stdout after the markdown when `--json -` is passed:

```json
{
  "week": "2025-W07",
  "tz": "America/Los_Angeles",
  "throughput": {
    "daily": [12, 9, 14, 11, 0, 6, 3],
    "sparkline": "▅▃█▄▁▂▁",
    "total": 55,
    "mean": 7.9,
    "peak_day": "2025-02-12"
  },
  "quality": {
    "near_miss_daily": [2, 1, 3, 2, 0, 1, 0],
    "near_miss_total": 9,
    "near_miss_rate": 0.164,
    "latency_p95_daily_ms": [820, 790, 910, 880, null, 760, 740],
    "latency_p95_week_ms": 861,
    "delta_vs_prior_week": { "near_miss_rate": -0.04, "latency_p95_ms": -31 }
  },
  "kb": {
    "entries_added": 18,
    "entries_total": 241,
    "kb_hit_rate": 0.31,
    "top_retrieved": [
      { "entry": "kb/deploys.md", "retrievals": 22, "last_retrieved": "2025-02-14T18:02:11Z" },
      { "entry": "kb/retry-policy.md", "retrievals": 17, "last_retrieved": "2025-02-13T09:41:55Z" },
      { "entry": "kb/schema-notes.md", "retrievals": 11, "last_retrieved": "2025-02-12T21:07:30Z" },
      { "entry": "kb/flaky-tests.md", "retrievals": 8, "last_retrieved": "2025-02-11T14:55:02Z" },
      { "entry": "kb/oncall.md", "retrievals": 6, "last_retrieved": "2025-02-09T08:12:44Z" }
    ]
  },
  "patterns": [
    { "pattern": "pr-review", "count": 19, "tool_chain": "git → read → test", "median_latency_ms": 640 },
    { "pattern": "bug-triage", "count": 11, "tool_chain": "read → grep → read", "median_latency_ms": 910 },
    { "pattern": "doc-update", "count": 8, "tool_chain": "read → write", "median_latency_ms": 430 },
    { "pattern": "dep-bump", "count": 6, "tool_chain": "git → test → write", "median_latency_ms": 1180 },
    { "pattern": "oncall-poke", "count": 4, "tool_chain": "mixed", "median_latency_ms": 275 }
  ],
  "warnings": []
}
```

Days with no tasks yield `null` in `latency_p95_daily_ms` rather than `0`, so a missing p95 is not confused with a fast one.

## KB utilization warning

The report fails when `kb_hit_rate` is below `0.2` for two consecutive weeks. The prior week's rate is taken from the stored digest for that week; if no stored digest exists, the current week alone cannot trigger the failure and the report proceeds with no warning.

On failure, the report is still written in full, then the run exits `1` and prints:

```
WARNING: kb_hit_rate 0.18 this week, 0.16 last week (threshold 0.20 for two
consecutive weeks). The KB is populated — 241 entries — but it is not being
used. Check retrieval wiring before adding more entries.
```

The same object appears in the JSON payload:

```json
"warnings": [
  {
    "code": "kb_underused",
    "kb_hit_rate": 0.18,
    "prior_kb_hit_rate": 0.16,
    "threshold": 0.2,
    "consecutive_weeks": 2,
    "entries_total": 241,
    "message": "KB is populated but not being used."
  }
]
```

A single week below `0.2` produces no warning and no failure.

## `weekly_digest` dashboard widget

The `weekly_digest` widget is the dashboard surface for the digest. It renders one Markdown page per week with five panels, and is driven by the same week selection and timezone rules as `report digest --week`. The widget page is a superset of the four-panel report: panels 1–4 below replace the report's panels, and panel 5 is new.

```
weekly_digest [<iso-week>] [--tz <iana-tz>] [--channel <name>] [--out <path>]
```

- Omitting `<iso-week>` renders the most recently completed week, matching `report digest --week`.
- `--channel` is the same channel accepted by `digest send`; passing it here only selects the destination, it does not send.

### 1. Volume and success rate trend

- Daily task count for the seven days, Monday through Sunday, and the week total.