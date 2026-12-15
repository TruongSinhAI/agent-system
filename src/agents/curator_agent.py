# CuratorAgent

Nightly maintenance agent for the knowledge base (KB). Runs after the daily task
cycle, clusters recent knowledge records, distorts recurring ones into reusable
rules, retires entries that nobody uses, and reports on what the system learned
— and where it contradicted itself.

## Schedule

Registered as a nightly job via cron:

```bash
agent schedule add --job kb-curate --cron '0 2 * * *'
```

- **Job name:** `kb-curate`
- **Cron:** `0 2 * * *` (02:00 local, daily)
- **Idempotency:** the job takes a `kb` write lock for its run; a second
  invocation while a run holds the lock exits `0` and logs `skipped: lock held`.
- **Timeout:** 30 minutes hard kill; partial runs are resumable via
  `agent run kb-curate --resume`.

## Nightly pass

Each run executes five stages in order. Every stage is logged and counted so the
summary report can report them.

### 1. Cluster the last 24h by `task_type`

Knowledge records written since the previous run are grouped by their
`task_type` field. No similarity model is involved — the grouping key is the
record's own declared task type.

```bash
kb curate cluster --window 24h --dry-run   # preview clusters, write nothing
kb curate cluster --window 24h             # materialize clusters
```

- Window is `[now - 24h, now)` on `created_at`; records older than the window
  are ignored for promotion but still considered for demotion.
- Clusters are recorded as `cluster_id` on each member record; the clustering
  step is a full recompute, so stale cluster links never survive a run.
- `task_type: unclassified` records form no cluster and are skipped.

### 2. Promote clusters into `knowledge/patterns.md`

A cluster is promoted when it has **at least 5 supporting entries**. Promotion
appends one distilled rule to `knowledge/patterns.md`.

```bash
kb curate promote --min-entries 5 --dry-run
kb curate promote --min-entries 5
```

- **Rule shape:** a one-line statement of the pattern, a bullet list of the
  concrete steps observed across the cluster, and a provenance footer listing
  the contributing `entry_id`s and the `task_type` they came from.
- **Rule identity:** rules are keyed by `pattern:<task_type>:<slug>`. Re-running
  the curator updates an existing rule in place rather than appending a second
  copy; the update notes `supersedes` and keeps the prior wording under a
  `## Revision history` heading.
- Supporting entries are tagged `promoted_into: <rule_id>` and their
  `confidence` is raised to `high`.
- Clusters with fewer than 5 entries are left untouched and counted as
  `sub_threshold` in the report.

### 3. Demote or archive stale entries

Any knowledge record not retrieved for **30 days** is a demotion candidate.

```bash
kb curate demote --older-than 30d --dry-run
kb curate demote --older-than 30d --archive-after 90d
```

- "Not retrieved" means no retrieval since `last_retrieved_at` (falls back to
  `created_at` if never retrieved).
- **Demotion:** records idle for 30 days move to `state: stale`. Stale records
  remain retrievable; they are ranked below fresh records and flagged in
  retrieval output.
- **Archive:** records idle for 90 days (configurable) move from `stale` to
  `state: archived` and are excluded from default retrieval and from clustering.
- Excluded from both steps: records with `confidence: pinned`, records promoted
  into a rule in stage 2, and records referenced by an open research task.

### 4. Flag contradictions into `knowledge/conflicts.md`

Every newly promoted rule is checked against the existing rule set and against
non-archived knowledge records for contradictions.

```bash
kb curate conflicts --dry-run
kb curate conflicts
```

- **Detected as contradictory when:** the rule's conditions overlap with an
  existing rule or record's conditions, and their recommended actions differ
  (opposing directives, mutually exclusive thresholds, or a superseded step
  still marked `confidence: high`).
- Each finding is **appended** to `knowledge/conflicts.md` as a dated block:

  ```markdown
  ## 2026-03-14 — pattern:refactor:extract-validator
  - Conflicts with: kb/entry/8f31c2 (confidence: high)
  - Disagreement: rule says drop the adapter layer; entry says retain for v1 API
  - Evidence: 7 entries vs. 41 retrievals on the entry
  - Status: awaiting human review
  - Resolution: _unresolved_
  ```

- Appends only — the curator never edits or deletes an existing conflict entry,
  and never resolves one. Resolution is a human act: set `Status:` and
  `Resolution:` by hand.
- A conflict finding does **not** block promotion; the rule is still written to
  `knowledge/patterns.md` and marked `review: pending` until the conflict is
  resolved by hand.

### 5. Emit the summary report

```bash
kb curate report --date today
```

The report is written to `reports/kb_curation_YYYY-MM-DD.md` and covers the
completed run:

| Section | Contents |
| --- | --- |
| **Window** | Time range covered, records in scope, records skipped |
| **Clusters** | Clusters formed, size distribution, sub-threshold count |
| **Promotions** | Rules added or updated in `knowledge/patterns.md`, with contributing entries |
| **Retirements** | Records demoted to `stale`, records archived, and exclusion reasons |
| **Conflicts** | Contradictions appended to `knowledge/conflicts.md`, with links to the rule and the conflicting record |
| **Unresolved** | Count of `awaiting human review` conflict blocks carried forward |

`kb curate report --date <YYYY-MM-DD>` re-renders any past report from stored
run metrics.

## Manual invocation

```bash
agent run kb-curate                    # full nightly pass, right now
agent run kb-curate --stage promote    # single stage
agent run kb-curate --dry-run          # report intended changes, write nothing
```

## Configuration

| Key | Default | Meaning |
| --- | --- | --- |
| `curate.window` | `24h` | Lookback window for clustering |
| `curate.cluster_by` | `task_type` | Grouping key for clustering |
| `curate.promote_min_entries` | `5` | Supporting entries required to promote a cluster |
| `curate.patterns_path` | `knowledge/patterns.md` | Destination for distilled rules |
| `curate.stale_after` | `30d` | Inactivity before demotion to `stale` |
| `curate.archive_after` | `90d` | Inactivity before archive |
| `curate.conflicts_path` | `knowledge/conflicts.md` | Append target for contradiction findings |
| `curate.report_path` | `reports/kb_curation_YYYY-MM-DD.md` | Summary report destination |