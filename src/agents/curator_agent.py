# Curator

Nightly maintenance agent for the knowledge base (KB). Runs after the daily task
cycle, reads the day's task traces, quality scores, and near-misses, clusters
them by `task_type`, and drafts a small batch of candidate KB entries plus a
couple of proposed prompt or rule edits. Proposals are written to
`.data/curator_proposals.jsonl` and surfaced as a human-reviewable diff.
Accepting a proposal through `system curate --review` promotes it into the KB
and logs it with a provenance link back to the source task IDs, so every entry
carries its evidence.

## Schedule

Registered as a nightly job via cron:

```bash
curator schedule add --cron '0 2 * * *'
```

- **Agent:** `curator`
- **Cron:** `0 2 * * *` (02:00 local, daily)
- **CLI:** `curator run --nightly`
- **Idempotency:** the job takes a `kb` write lock for its run; a second
  invocation while a run holds the lock exits `0` and logs `skipped: lock held`.
- **Timeout:** 30 minutes hard kill; partial runs are resumable via
  `curator run --nightly --resume`.

## Nightly pass

Each run executes five stages in order. Every stage is logged and counted so the
run report can state them.

### 1. Read the day's inputs

Three input streams are pulled for the window:

- **Task traces** — the ordered tool invocations, arguments, and latencies of
  every task completed in the window.
- **Quality scores** — the per-task score assigned at close-out, including the
  score's own justification note.
- **Near-misses** — tasks that failed, were retried, or were corrected by a
  human, with the correction text.

```bash
curator collect --window 24h --dry-run   # preview inputs, write nothing
curator collect --window 24h             # materialize the input set
```

- Window is `[now - 24h, now)` on `created_at`; inputs older than the window are
  ignored for proposal drafting but still counted in the run report.
- The input set is a full recompute, so stale input links never survive a run.
- Traces with `task_type: null` form no cluster and are skipped.

### 2. Cluster by `task_type`

Collected inputs are grouped by their `task_type` field. No similarity model is
involved; the grouping key is the trace's own task type, computed once at write
time.

```bash
curator cluster --window 24h --dry-run
curator cluster --window 24h
```

- Clusters are recorded as `cluster_id` on each member input; the clustering
  step is a full recompute, so stale cluster links never survive a run.
- Cluster statistics kept for drafting: member count, mean and median quality
  score, and the set of near-miss corrections.

### 3. Draft proposals

From the clusters the curator drafts **3-5 candidate KB entries** and **1-2
proposed prompt or rule edits**.

```bash
curator draft --kb 3-5 --edits 1-2 --dry-run
curator draft --kb 3-5 --edits 1-2
```

- **KB entry shape:** a title, the `task_type`, the parameterized tool sequence
  (arguments replaced by `<param>` placeholders with observed values listed as
  examples), the mean quality score, the median latency, and a provenance list
  of contributing task IDs.
- **Edit shape:** the target (a prompt file or a rule), the unified diff, the
  rationale, and the task IDs that motivated it. At most one edit per target.
- **Selection:** KB entries are drawn from the largest clusters first, then by
  quality score descending; near-miss clusters are preferred over clean ones
  when sizes tie. Edits are drawn only from clusters carrying a repeated human
  correction.
- Draft counts are clamped to the configured range; a run with too little
  material drafts fewer and reports `thin` rather than padding.

### 4. Write proposals

All drafts are appended to `.data/curator_proposals.jsonl`, one JSON object per
line:

```json
{"proposal_id":"cur-2024-01-01-001","kind":"kb_entry","task_type":"deploy_rollback","status":"proposed","title":"Roll back a failed deploy","sequence":["deploy","health_check","rollback"],"quality_mean":0.82,"latency_median_ms":41200,"source_task_ids":["t_8812","t_8815","t_8831"]}
{"proposal_id":"cur-2024-01-01-002","kind":"rule_edit","target":"rules/deploy.md","status":"proposed","rationale":"3 near-misses skipped the health check","source_task_ids":["t_8831","t_8840"]}
```

- Proposals are keyed by `proposal_id`; re-running the curator never duplicates
  an accepted or rejected proposal, and re-drafts of the same material update
  the existing line in place, noting `supersedes`.
- The file is append-only for new proposals and is never compacted by the run.

### 5. Open a human-reviewable diff

The written proposals are rendered as a single reviewable diff and opened for
the operator:

```bash
curator diff --open
```

- New KB entries appear as added files under `knowledge/`; rule and prompt edits
  appear as unified diffs against the current file.
- Each hunk is annotated with its `proposal_id` and the source task IDs, so the
  reviewer can see the evidence without leaving the diff.
- The diff is regenerated on every run; proposals left untouched stay
  `proposed` until reviewed.

## Reviewing proposals

```bash
system curate --review                # interactive accept/reject
system curate --review --accept cur-2024-01-01-001
system curate --review --reject cur-2024-01-01-002 --reason "duplicate of kb/deploy.md"
system curate --review --list         # proposals still pending
```

- `--accept` applies the proposal (writes the KB entry or the edit), flips its
  status to `accepted`, and appends a provenance line.
- `--reject` flips its status to `rejected` with a reason; rejected proposals
  are never re-drafted against the same source task IDs.
- Review is idempotent per `proposal_id`; a second accept is a no-op that exits
  `0`.

## Provenance log

Accepted proposals are logged one line at a time to `logs/curator_provenance.log`:

```
2024-01-01T02:14:09 accept proposal=cur-2024-01-01-001 kind=kb_entry path=knowledge/deploy_rollback.md tasks=t_8812,t_8815,t_8831
```

The same task IDs are embedded in the promoted artifact