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

## `digest weekly`

A compact, ops-facing digest of the preceding ISO week. Unlike `report weekly`, which is a full analytical document, `digest weekly` is a one-screen summary intended for standups and for the dashboard's `weekly-digest-lite` widget. It writes to `reports/<iso_week>.md` and appends a one-line summary to a running history file so week-over-week deltas are computable.

### Usage

```
kb digest weekly [--week <iso_week>] [--since <date>] [--until <date>]
                 [--top <n>] [--notify <webhook>] [--format md|json]
                 [--dry-run] [--stdout]
```

| Flag | Default | Description |
| --- | --- | --- |
| `--week <iso_week>` | previous ISO week | Target week, e.g. `2025-W07`. Overrides `--since`/`--until`. |
| `--since <date>` | week start | Inclusive lower bound (ISO date). |
| `--until <date>` | week end | Inclusive upper bound. |
| `--top <n>` | `5` | Number of task types to list in the volume panel. |
| `--notify <webhook>` | — | Deliver the digest using the same host inference and retry rules as `report weekly`. |
| `--format` | `md` | `md` writes the digest; `json` emits the raw metrics payload. |
| `--dry-run` | — | Compute and render without writing to disk, appending to history, or notifying. |
| `--stdout` | — | Write to stdout instead of `reports/`. |

### Output path

`reports/<iso_week>.md`, e.g. `reports/2025-W07.md`. The directory is created if missing; re-running overwrites and keeps the prior version as `<iso_week>.md.bak`.

### History file

After a successful write, a single line is appended to `reports/history.jsonl`:

```
{"week":"2025-W07","tasks":318,"success_rate":0.874,"p95_ms":4120,"top_task_type":"ingest","new_kb_entries":27,"degraded":4}
```

The line is the only source of week-over-week deltas: each delta in the

### Panels

The digest renders exactly five panels, in this order. Each panel is emitted both as a Markdown section and as a JSON object under the matching `panels` key, so the dashboard and the file never diverge.

| # | Panel | Window | Source |
| --- | --- | --- | --- |
| 1 | `throughput_trend` | 14 days ending at `--until` | task ledger |
| 2 | `near_miss_rate_trend` | 14 days ending at `--until` | `near_miss_events.jsonl` |
| 3 | `top_task_clusters` | target week | task ledger, clustered by task type |
| 4 | `kb_growth` | target week | KB index |
| 5 | `compounding_index` | target week | KB index |

**1. Throughput trend (14 days).** Daily completed-task counts for the 14 days ending on the target week's end date, rendered as a sparkline plus a table of `date`, `tasks`, `success_rate`. Days with no activity are emitted as `0`, not omitted, so the series is always 14 points long.

**2. Near-miss rate trend (14 days).** Near-miss events are read from `near_miss_events.jsonl` and bucketed by the same 14-day window. The rate is `near_misses / tasks` per day, reported to three decimals alongside the raw counts. Days where the ledger has no tasks are reported as `null` rather than `0.0` to avoid a false zero rate.

**3. Top task clusters by volume.** The `--top <n