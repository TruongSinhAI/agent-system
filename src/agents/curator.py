# Curator Agent (Weekly)

## Schedule
- **Cron:** `0 3 * * 0` (Sunday 03:00, local agent timezone)
- **Trigger:** time-based only; no manual invocation required, though `--manual` is supported for backfills.

## Inputs
Reads the trailing 7-day window (`now-7d .. now`) from:
- Raw traces: `traces/raw/*.jsonl`
- Degraded reports: `reports/degraded/*.md`
- Knowledge base snapshot: `kb/` (for promotion and decay accounting)
- Prior proposal queue: `proposals/queue.jsonl` (for deduplication)

## Output
Writes a markdown digest to `reports/weekly/<date>.md`, where `<date>` is the ISO week-ending date (`YYYY-MM-DD` of the Sunday run).

The digest contains exactly four sections:

1. **New patterns promoted to KB** — patterns that crossed the promotion threshold during the window, with source trace IDs, occurrence counts, and the KB entry they were written to.
2. **Top 3 degraded task types** — ranked by degraded-run count in the window, each with the observed failure signature and a *proposed fix* (concrete, actionable, one paragraph).
3. **KB growth/decay stats** — entries added, entries decayed/retired, net delta, hit-rate per top-level KB namespace, and stale-entry count.
4. **3 ranked improvement proposals** — emitted in the same JSON schema used by this analysis.

## Proposal emission
Each of the three ranked proposals is appended as a single line to `proposals/queue.jsonl` for human or automated approval.

```json
{
  "id": "prop-<yyyymmdd>-<n>",
  "rank": 1,
  "source": "curator-weekly",
  "window": { "from": "<iso-date>", "to": "<iso-date>" },
  "title": "<short imperative title>",
  "rationale": "<why, citing trace/report evidence>",
  "evidence": {
    "trace_ids": ["..."],
    "degraded_reports": ["reports/degraded/..."],
    "kb_entries": ["kb/..."]
  },
  "proposed_change": {
    "target": "<file|kb-namespace|config-key>",
    "action": "<add|modify|retire>",
    "detail": "<concrete description>"
  },
  "expected_impact": "<measurable expectation>",
  "risk": "<low|medium|high>",
  "status": "pending",
  "created_at": "<iso-8601>"
}
```

## Idempotency and safety
- Re-running for the same `<date>` overwrites `reports/weekly/<date>.md` and appends only proposals not already present in `proposals/queue.jsonl` (dedup on `title` + `target` + `action`).
- The curator never mutates `kb/` or `traces/` directly; promotion writes are staged through the existing KB write path, and proposals always land as `status: "pending"`.
- If the 7-day window contains zero traces and zero degraded reports, the digest is still written with an explicit "no activity in window" note and no proposals are appended.