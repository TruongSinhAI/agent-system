# agent digest

## `digest --window 7d --out reports/`

Builds a weekly digest from `metrics/daily.jsonl` and `knowledge/base.jsonl`, emitting a markdown report and a matching JSON report.

### Inputs
- `metrics/daily.jsonl` — per-task execution records (task type, tool sequence, retries, latency, tokens, cost, timestamp, success flag).
- `knowledge/base.jsonl` — knowledge entries with `seen_count`, `last_hit`, and a curated flag.
- `config/rules.md` — existing candidate/proposed rules (appended to, never rewritten).

### Flags
- `--window 7d` — digest window; the trailing 7 days ending at run time.
- `--out reports/` — destination directory. Writes `reports/week-<N>.md` and `reports/week-<N>.json`, where `N` is the ISO week number of the run.
- Always appends a diff-style summary to `reports/history.md`.

### Report sections (in order)
1. **Volume by task type** — task counts per type for the window, plus week-over-week delta (count and percent) per type and in total.
2. **Latency & cost by type** — p50 and p95 latency and cost per task type, each with deltas vs the prior window.
3. **Proven patterns** — top 10 knowledge entries by `seen_count`, with last-hit timestamp.
4. **Repeat work** — task-type clusters with **>20 volume** in the window and **no curated knowledge entry**, listed for curation.
5. **Candidate rules** — three auto-generated rules drawn from the highest-frequency successful tool sequences.

### Candidate rule generation
Rank observed tool sequences by frequency among successful runs only (retries excluded from the success filter). Take the top three and phrase each as:

```
- when <pattern> occurs, do <action>
```

where `<pattern>` is the leading tool sequence and `<action>` is the terminal step of that sequence. If fewer than three successful sequences exist, emit only those that exist; if none, the section reads `Candidate rules: none.`

### JSON report shape
`reports/week-<N>.json` mirrors the markdown sections:

```json
{
  "week": <N>,
  "window_days": 7,
  "volume_by_type": [{"type": "<t>", "count": <n>, "prev": <p>, "delta": <d>, "pct": <x>}],
  "latency_by_type": [{"type": "<t>", "p50": <ms>, "p95": <ms>, "p50_delta": <d>, "p95_delta": <d>}],
  "cost_by_type": [{"type": "<t>", "cost": <c>, "cost_delta": <d>}],
  "proven_patterns": [{"entry": "<id>", "seen_count": <n>, "last_hit": "<ts>"}],
  "repeat_work": [{"type": "<t>", "volume": <n>, "curated": false}],
  "candidate_rules": ["when <pattern> occurs, do <action>"]
}
```

### Scheduling
Registered via cron at **Sunday 23:00**:

```
0 23 * * 0  digest --window 7d --out reports/ >> reports/history.md 2>&1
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
repeat_work_clusters: <count>
candidate_rules: <count>
```