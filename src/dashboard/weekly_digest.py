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

A compact, ops-facing digest of the preceding ISO week. Unlike `report weekly`, which is a full analytical document, `digest weekly` is a one-screen summary intended for standups and for the dashboard's `weekly-digest-lite` widget. It writes to `reports/weekly/<iso_week>.digest.md`.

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
| `--top <n>` | `10` | Number of signatures to list in the volume and unautomated panels. |
| `--notify <webhook>` | — | Deliver the digest using the same host inference and retry rules as `report weekly`. |
| `--format` | `md` | `md` writes the digest; `json` emits the raw metrics payload. |
| `--dry-run` | — | Compute and render without writing to disk or notifying. |
| `--stdout` | — | Write to stdout instead of `reports/weekly/`. |

### Output path

`reports/weekly/<iso_week>.digest.md`, e.g. `reports/weekly/2025-W07.digest.md`. The directory is created if missing; re-running overwrites and keeps the prior version as `<iso_week>.digest.md.bak`.

### Digest sections

The generated Markdown contains the following sections, in order.

#### 1. Headline

Total tasks executed for the week and the week's success rate (tasks that completed without retry, escalation, or human hand-off), plus week-over-week deltas for both.

```
| Tasks | Success rate | Δ tasks | Δ success |
|-------|--------------|---------|-----------|
| 318   | 87.4%        | +6.1%   | -1.9pp    |
```

#### 2. Top signatures by volume

The `--top` highest-volume task signatures, each with its **playbook coverage %** — the share of that signature's runs that were dispatched to a matching playbook rather than to the generic planner. Coverage below 50% is flagged `⚠`.

```
| Signature                                  | Runs | Playbook coverage |
|--------------------------------------------|------|-------------------|
| refactor/auth-middleware/retry-exhausted   | 41   | 78%               |
| ingest/pdf-ocr/low-confidence              | 33   | 44% ⚠            |
```

#### 3. Latency trend sparkline

A 7-day sparkline of `p50` and `p95` wall-clock latency across all task types, with the prior week's `p95` as a dashed reference. Rendered as inline Unicode blocks in Markdown; in `json` it is emitted as two arrays of per-day values.

#### 4. Cost per task trend

Cost per task (tokens × configured unit price, plus tool spend) per day for the week, with the 4-week median as a baseline overlay. Days more than 25% above the baseline are marked.

#### 5. Knowledge base growth

Entries **added**, **accepted** (promoted into an active playbook), and **demoted** (moved back out of active playbooks) per day, plus net growth and cumulative KB size at week end.

#### 6. Top unautomated signatures

The `--top` highest-volume signatures still routed to `planned` — i.e. signatures with no active playbook, so every run falls through to the generic planner. Each row shows estimated **daily time savings** and **token savings** if the signature were promoted to a playbook, derived from the median planner-run duration and token cost minus the median playbook-run duration and token cost for the same task type.

```
| Signature                                  | Runs | Status  | Est. daily time saved | Est. daily tokens saved |
|--------------------------------------------|------|---------|-----------------------|-------------------------|
| ingest/pdf-ocr/low-confidence              | 33   | planned | 26m                   | 148k                    |
| sync/notion-conflict/last-write-wins       | 21   | planned | 14m                   | 71k                     |
```

Savings are estimates, not measurements; they assume the promoted playbook reproduces the median playbook-run profile for that task type.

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
| Task type      | n  |