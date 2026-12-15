# Dashboard

A `Dashboard` tab renders an at-a-glance operational summary of the agent's recent
activity. It can be viewed as a CLI table or exported as a self-contained HTML report.

```
report dashboard [--window 14d] [--format table|html] [--out <path>] [--no-html]
```

| Flag | Default | Description |
| --- | --- | --- |
| `--window` | `14d` | Reporting window. Accepts `Nd`, `Nw`, or `since <ISO date>`. |
| `--format` | `table` | Render as a CLI table or emit HTML. |
| `--out` | `./dashboard.html` | Output path when `--format html`. |
| `--open` | `false` | Open the exported HTML in the default browser. |
| `--no-color` | `false` | Disable ANSI styling in the CLI table. |

The dashboard is read-only. Every panel is computed from the same normalized event
stream (`tasks`, `kb_events`, `replays`), so panel totals reconcile.

---

## Panel 1 — Throughput & Quality

Volume and outcome health over the window.

```
┌ THROUGHPUT & QUALITY ─────────────────────────────────────────────┐
│ Tasks/day (14d)      182        ▲ +11% vs prior window            │
│ Success rate         94.3%      ▲ +1.8pt                          │
│ Soft-failure rate     3.1%      ▼ +0.6pt  (worse)                 │
│ p95 latency          4.8s                                        │
│ Latency sparkline    ▁▂▃▂▄▃▅▄▆▅▇▆▅▃                              │
└───────────────────────────────────────────────────────────────────┘
```

| Metric | Definition |
| --- | --- |
| Tasks/day | `count(tasks) / window_days`, rounded to one decimal. |
| Success rate | `tasks(status = ok) / tasks(total)`. |
| Soft-failure rate | `tasks(status = soft_fail) / tasks(total)`. Soft failures are tasks that completed but logged recoverable errors, retried internally, or fell back to a degraded path. |
| p95 latency | 95th percentile of `task.duration_ms`. Computed per window, not per day. |
| Latency sparkline | 14 buckets of daily p95 latency, rendered with `▁▂▃▄▅▆▇█`. A trailing `·` marks buckets with no tasks. |

Deltas compare against the immediately preceding window of equal length. A metric
that moved in the undesirable direction is marked `(worse)`.

---

## Panel 2 — Knowledge Growth

How the knowledge base is expanding, and whether it is actually being used.

```
┌ KNOWLEDGE GROWTH ─────────────────────────────────────────────────┐
│ Entries added   37                                                │
│ Entries merged   9                                                │
│ Entries pruned   4                                                │
│ Net growth     +33   (14d)                                        │
│ KB coverage     61% of task categories                            │
│                                                                   │
│ Top 5 most-hit entries                                            │
│  1  kb:http-retry-backoff          214 hits   91% ok              │
│  2  kb:sql-pg-lock-timeouts        168 hits   88% ok              │
│  3  kb:csv-encoding-detection      122 hits   96% ok              │
│  4  kb:docker-layer-caching         97 hits   74% ok  ⚠ stale     │
│  5  kb:rate-limit-429-handling      81 hits   93% ok              │
│                                                                   │
│ Uncovered categories (by volume): auth-oauth 143, pdf-extract 96, │
│   webhook-signing 71, cron-scheduling 44                          │
└───────────────────────────────────────────────────────────────────┘
```

- **added / merged / pruned** are counted over the window from the `kb_events` log.
  A merge contributes one `merged` event and retires the source entries; a prune
  contributes one `pruned` event and is reversable for 30 days.
- **KB coverage %** is the share of task categories, weighted by task volume, that
  have at least one live KB entry tagged to that category. Unweighted category
  coverage is shown in the HTML export as a secondary figure.
- **Most-hit entries** rank by retrieval count. `ok` is the success rate of tasks
  that retrieved the entry. Entries whose last successful use is older than 30 days
  are flagged `⚠ stale`.
- **Uncovered categories** lists the highest-volume categories with zero KB entries.

---

## Panel 3 — Reliability

Whether the regression suite is holding, and where the runtime is struggling.

```
┌ RELIABILITY ──────────────────────────────────────────────────────┐
│ Golden replay pass rate   88.4%                                   │
│ Trend                     ▅▅▆▆▆▇▇▇██▇▇▇▇▇  (14 runs)              │
│ Runs 214 / 242 passed · 3 consecutive green runs                  │
│                                                                   │
│ Top 5 most-retried task types                                     │
│  1  http.fetch          3.2 avg retries   412 tasks   61% retried │
│  2  db.query            2.4 avg retries   288 tasks   44% retried │
│  3  file.parse          1.9 avg retries   155 tasks   33% retried │
│  4  api.post            1.7 avg retries   140 tasks   29% retried │
│  5  shell.exec          1.6 avg retries   121 tasks   27% retried │
└───────────────────────────────────────────────────────────────────┘
```

- **Golden replay pass rate** is the pass rate of the most recent replay run in the
  window. The trend sparkline plots one point per run, ordered oldest to newest.
- **Consecutive green runs** counts runs at or above the pass-rate threshold
  (default 95%), used to judge whether a regression is settled.
- **Most-retried task types** rank by mean retries per task, with retry rate
  (share of tasks that retried at least once) shown alongside so a high mean on a
  low-volume type is not mistaken for a systemic problem.

---

## Panel 4 — Recommendations

Auto-generated hints. Each recommendation carries a rule id, an evidence line, and
a suggested action. Recommendations are advisory; none are applied automatically.

```
┌ RECOMMENDATIONS ──────────────────────────────────────────────────┐
│ 1. [RETRY-HOTSPOT]  task type `http.fetch` averages 3.2 retries   │
│    — candidate for a dedicated handler.                           │
│      Evidence: 412 tasks, 61% retried, 38% of all retry volume.   │
│      Action: report handlers suggest http.fetch                   │
│                                                                   │
│ 2. [KB-GAP]  KB has 0 entries for the 4 highest-volume task       │
│    categories: auth-oauth, pdf-extract, webhook-signing,          │
│    cron-scheduling (354 tasks, 21% of window volume).             │
│      Action: report kb seed <category>                            │
│                                                                   │
│ 3. [SOFT-FAIL-RISE]  soft-failure rate rose 0.6pt to 3.1%;        │
│    72% of the increase comes from `db.query`.                     │
│      Action: report tasks --type db.query --status soft_fail      │
│                                                                   │
│ 4. [STALE-ENTRY]  `kb:docker-layer-caching` is the 4th most-hit   │
