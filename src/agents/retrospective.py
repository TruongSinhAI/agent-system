# `retro` agent

Daily retrospective agent. Runs on a cron, reads the last 24 hours of task logs and metric rollups, clusters tasks by `task_type`, and writes proposals to `proposals/{date}.md`. Proposals are applied only on explicit review via `retro --apply <id>`.

## Invocation

```
retro                 # run for the last 24h, write proposals/{date}.md
retro --apply <id>    # commit a single proposal after review
retro --since 48h     # override the lookback window
retro --dry-run       # emit proposals to stdout, do not write the file
```

Cron entry:

```cron
17 3 * * *  retro >> var/log/retro.log 2>&1
```

## Inputs

| Source | Path | Used for |
| --- | --- | --- |
| Task logs | `var/log/tasks/{date}.jsonl` | task_type, tool sequence, retries, duration |
| Metric rollups | `var/metrics/rollup-{date}.json` | p50/p95 latency per task_type, retry counts |
| KB index | `kb/index.json` | entry id, retrieval hit counters, last_hit |

A missing rollup for a day degrades that day to log-only analysis; the proposal header records `metrics: partial`.

## Clustering

Tasks are grouped by exact `task_type`. Within a group, the tool sequence is normalized to a signature: tool names only, arguments dropped, consecutive repeats collapsed (`read,read,write` → `read,write`). Signatures are compared by Jaccard similarity over the tool set plus sequence-order edit distance; two signatures are "near-identical" at similarity ≥ 0.9.

## Proposal sections

`proposals/{date}.md` contains exactly three sections, in this order.

### 1. KB candidates

Task types run more than 5 times in the window whose tasks share a near-identical tool signature. Each candidate becomes a new KB entry keyed on the task_type and the modal signature.

```diff
--- /dev/null
+++ kb/entries/{task_type}.md
@@
+# {task_type}
+
+Observed {n}x in 24h, signature `{sig}` ({sim} similarity).
+
+1. {step}
+2. {step}
```

### 2. Rule candidates

Any task_type where `retries > 0` or p95 latency exceeded 2x the median latency for that type. Emits a rule, not a KB entry.

```diff
--- a/rules/{task_type}.rule
+++ b/rules/{task_type}.rule
@@
+retries: {n} in 24h; p95 {p95}ms vs median {med}ms ({ratio}x)
+on_retry: {action}
+on_slow: {action}
```

### 3. Dead-weight candidates

KB entries with `last_hit` older than 30 days, or zero retrieval hits in 30 days. Emitted as a removal diff.

```diff
--- a/kb/index.json
+++ b/kb/index.json
@@
-    { "id": "{entry_id}", "last_hit": "{date}", "hits_30d": 0 },
```

## Proposal ids

`{date}-{section}-{slug}`, e.g. `2024-06-11-kb-deploy`, `2024-06-11-rule-ingest`, `2024-06-11-dead-index-v3`. Ids are stable within a date; re-running the same day rewrites the file and keeps existing ids.

## Apply

`retro --apply <id>` re-reads `proposals/{date}.md`, locates the block by id, verifies the diff still applies cleanly, commits it with message `retro: {id}`, and appends the id to `var/log/retro-applied.log`. A diff that no longer applies exits non-zero and leaves the file untouched. Unapplied proposals expire after 14 days.