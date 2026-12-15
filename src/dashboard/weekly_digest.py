# Weekly Report & Dashboard

## `report weekly`

Generates a Markdown digest of the preceding ISO week and writes it to `reports/weekly/<iso_week>.md`.

### Usage

```
kb report weekly [--week <iso_week>] [--since <date>] [--until <date>]
                 [--notify <webhook>] [--format md|json] [--dry-run] [--stdout]
```

| Flag | Default | Description |
| --- | --- | --- |
| `--week <iso_week>` | previous ISO week | Target week, e.g. `2025-W07`. Overrides `--since`/`--until`. |
| `--since <date>` | week start | Inclusive lower bound (ISO date). |
| `--until <date>` | week end | Inclusive upper bound. |
| `--notify <webhook>` | — | Deliver the digest to Slack or Teams. See [Notification delivery](#notification-delivery). |
| `--format` | `md` | `md` writes the Markdown digest; `json` emits the raw metrics payload. |
| `--dry-run` | — | Compute and render without writing to disk or notifying. |
| `--stdout` | — | Write to stdout instead of `reports/weekly/`. |

### Output path

`reports/weekly/<iso_week>.md`, e.g. `reports/weekly/2025-W07.md`.
The directory is created if missing. Re-running for the same week overwrites the file; the previous version is kept as `<iso_week>.md.bak`.

### Notification delivery

`--notify <webhook>` accepts a URL. The payload shape is inferred from the host:

- `hooks.slack.com` → Slack `Block Kit` message (`text` fallback + section blocks).
- `office.com` / `outlook.com` → Microsoft Teams `MessageCard`.
- Anything else → generic JSON `{"text": ..., "markdown": ...}`.

Delivery is retried 3 times with exponential backoff (1s, 2s, 4s) on 5xx or 429. A failed notification never fails the command: the digest is still written, and the exit code is `0` with a warning on stderr unless `--strict-notify` is passed.

Webhook URLs are resolved from `--notify`, else `KB_NOTIFY_WEBHOOK`, else `notify.webhook` in config. URLs are never logged in full; only the host and last 4 characters of the path are recorded in the run log.

---

## Digest sections

The generated Markdown contains the following sections, in order.

### 1. Summary

Headline counts for the week: tasks executed, tasks verified, new KB entries, promotions, evictions, probe pass rate, and week-over-week deltas.

### 2. Volume trend

Task volume per day (Mon–Sun) with a 4-week trailing baseline overlay.

```
| Day | This week | 4w median | Δ |
|-----|-----------|-----------|---|
| Mon | 42        | 37        | +13% |
```

### 3. Verified vs declared rate gap

For each task type: `declared_rate` (what the agent claimed) and `verified_rate` (what independent checks confirmed), plus the gap in percentage points. Gaps above 10pp are flagged `⚠`.

### 4. Task duration percentiles

`p50` and `p95` wall-clock duration grouped by task type.

```
| Task type      | n  | p50  | p95  | p95/median |
|----------------|----|------|------|------------|
| refactor       | 18 | 4m12 | 21m03| 5.0x       |
```

### 5. Top-5 task types by frequency

Ranked by count, with share of total volume and count trend vs prior week.

### 6. KB growth curve

Entries **added**, **promoted**, and **evicted** per day, plus net growth and cumulative KB size at week end.

### 7. Probe pass rate

Pass/fail counts for the probe suite run during the week, broken out by probe category, with the failing probe list.

### 8. Knowledge gaps

Task-type signatures observed **>= 5 times** in the window that produced **no matching KB entry**. A signature is the normalized tuple `(task_type, tool_sequence, error_class)`; "no matching entry" means no KB entry with similarity score `>= 0.75` against the signature embedding at the time any of the tasks ran.

```
| Signature                                  | Seen | Last seen | Nearest entry (score) |
|--------------------------------------------|------|-----------|-----------------------|
| refactor/auth-middleware/retry-exhausted   | 11   | 2025-02-14| kb#482 (0.61)         |
```

Threshold is configurable via `gaps.min_observations` (default `5`) and `gaps.similarity_floor` (default `0.75`).

### 9. Notes & follow-ups

Auto-generated: newly surfaced gaps, probes failing more than once, and task types whose verified/declared gap widened week over week.

---

## Dashboard widget

The dashboard renders a `weekly-digest` widget backed by the same metrics payload as `report weekly`, so the numbers always agree.

Widget configuration:

```yaml
widgets:
  - type: weekly-digest
    title: "This week"
    refresh: 15m
    panels:
      - volume_trend
      - verified_vs_declared
      - duration_percentiles
      - top_task_types
      - kb_growth
      - probe_pass_rate
      - knowledge_gaps
    link: "reports/weekly/{iso_week}.md"
```

Panel behaviour:

- **Volume trend** — line chart, this week vs 4-week median band.
- **Verified vs declared** — diverging bar per task type; bars beyond ±10pp render amber.
- **Duration percentiles** — paired bars (p50/p95) per task type, log-scaled y-axis when spread exceeds 10x.
- **Top-5 task types** — horizontal bar with count labels.
- **KB growth** — stacked area (added / promoted / evicted) with a net-growth line.
- **Probe pass rate** — donut plus a failing-probe list.
- **Knowledge gaps** — table of signatures at or above the observation threshold, with nearest-entry similarity; rows are clickable through to the underlying task runs.

The widget header includes a link to the current week's digest file and a "Send now" action that triggers `report weekly --notify <configured webhook>`.