```markdown
# agent digest

## `agent digest --weekly [--out reports/week-N.md]`

Renders a one-page weekly digest from `metrics/daily.jsonl` and `knowledge/base.jsonl`.

### Inputs
- `metrics/daily.jsonl` — per-task execution records (signature, retries, latency, tokens, cost, timestamp).
- `knowledge/base.jsonl` — knowledge entries with hit counts and last-hit timestamps.
- `config/rules.md` — existing candidate/proposed rules (appended to, never rewritten).

### Output
- Default path: `reports/week-N.md`, where `N` is the ISO week number of the digest run.
- `--out <path>` overrides the destination.
- Always appends a diff-style summary to `reports/history.md`.

### Report sections (in order)
1. **Totals & trend** — total tasks this week, plus delta vs prior week (count and percent).
2. **Retries** — overall retry rate, and top-5 task signatures by retry count.
3. **Latency** — p50 and p95 for this week with deltas vs prior week.
4. **Cost** — total token cost and cost-per-task, with deltas vs prior week.
5. **Knowledge usage** — top-10 knowledge entries by hits.
6. **Stale knowledge** — zero-hit entries (no hits in the window), listed for review.
7. **Proposed rules** — generated section (see below).

### Proposed rules generation
A task signature qualifies as a candidate rule when, over the week window:
- it ran **>= 20 times**, and
- it had **0 retries**, and
- its retry variance is **0**.

Each qualifying signature is emitted as one candidate line for `config/rules.md`:

```
- candidate: <signature> — <runs> runs, 0 retries, 0 retry-variance (week <N>)
```

If no signature qualifies, the section reads `Proposed rules: none.`

### Scheduling
Registered via cron at **Sunday 23:00**:

```
0 23 * * 0  agent digest --weekly >> reports/history.md 2>&1
```

### History append
After each run, append a diff-style summary to `reports/history.md`:

```
--- week-<N>
+++ week-<N>
tasks: <prev> -> <cur> (<delta>)
retry_rate: <prev>% -> <cur>%
p50: <prev>ms -> <cur>ms
p95: <prev>ms -> <cur>ms
cost_per_task: <prev> -> <cur>
proposed_rules: <count>
```
```