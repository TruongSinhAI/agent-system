```markdown
# CuratorAgent

Nightly maintenance agent for the knowledge base (KB). Runs after the daily task
cycle, tidies the corpus, promotes or demotes entries based on real usage, and
reports on what the system learned — and what it failed to learn.

## Schedule

Registered as a nightly job via cron:

```bash
agent schedule add --job curator --cron '0 2 * * *'
```

- **Job name:** `curator`
- **Cron:** `0 2 * * *` (02:00 local, daily)
- **Idempotency:** the job takes a `kb` write lock for its run; a second
  invocation while a run holds the lock exits `0` and logs `skipped: lock held`.
- **Timeout:** 30 minutes hard kill; partial runs are resumable via
  `agent run curator --resume`.

## Nightly pass

Each run executes five stages in order. Every stage is logged and counted so the
digest can report them.

### 1. Cluster by signature similarity

Entries are fingerprinted into a **signature**: the normalized tuple of
`(task_intent, domain, key_entities, resolution_shape)`. Entries with an
identical signature are trivially duplicates; the rest are clustered by
similarity over that fingerprint.

```bash
kb cluster --dry-run          # preview clusters, write nothing
kb cluster                    # materialize clusters into the index
```

- Similarity threshold: cosine ≥ `0.85` on the signature vector.
- Clusters are stored as `cluster_id` on each member entry; re-clustering is a
  full recompute, so stale cluster links never survive a run.
- Entries below threshold remain singletons and are left untouched.

### 2. Merge duplicates

Each cluster with more than one member collapses to a **canonical entry**.

- **Canonical selection:** highest `hit_count`; ties broken by most recent
  `verified_at`, then by shortest `entry_id` for determinism.
- **`hit_count` is summed** across all merged members and written to the
  canonical entry.
- Aliases, tags, and provenance links from every member are unioned onto the
  canonical entry.
- Conflicting fields are resolved by keeping the newest value; the prior values
  are preserved in the entry's `revision_history`.
- Merged members are replaced by tombstones pointing at the canonical `entry_id`
  so existing references resolve instead of 404ing.

```bash
kb merge --cluster <cluster_id>          # merge one cluster
kb merge --all --dry-run                 # preview every merge
```

### 3. Promote to `confidence: high`

An entry is promoted when **both** conditions hold:

- retrieved **≥ 3 times** (`hit_count >= 3`), and
- its outcomes are **verified** (`verified_outcome` present and not
  `disputed`, `failed`, or `unknown`).

Promotion sets `confidence: high` and records `promoted_at`. Entries already at
`confidence: high` are skipped. Promotion never overwrites an explicit
`confidence: pinned`.

```bash
kb promote --dry-run
kb promote
```

### 4. Demote to `stale`

An entry unused for **30 days** is demoted to `state: stale`.

- "Unused" means no retrieval since `last_retrieved_at` (falls back to
  `created_at` if never retrieved).
- Entries with `confidence: pinned` or an open research task referencing them
  are excluded from demotion.
- `stale` entries are still retrievable; they are simply ranked below fresh
  entries and flagged in retrieval output.

```bash
kb demote --dry-run
kb demote --older-than 30d
```

### 5. Emit the daily digest

```bash
kb digest --date today
```

The digest covers the completed nightly run and contains four sections:

| Section | Contents |
| --- | --- |
| **New entries** | Entries added in the last 24h, with author, source task, and initial confidence |
| **Top performers** | Entries ranked by `hit_count` and verified-outcome rate |
| **Stale count** | Number of entries now `stale`, plus how many were demoted this run |
| **Gaps** | Tasks that ran with no matching knowledge entry |

Digest output is written to `kb/digests/<date>.md` and appended to the digest
log. `kb digest --date <YYYY-MM-DD>` re-renders any past digest from stored run
metrics.

### 6. Queue gaps as research tasks

Every gap detected in stage 5 is auto-queued as a research task:

```bash
kb gap --queue --date today
```

- One task per distinct gap signature; repeat occurrences increment the task's
  `seen_count` rather than creating duplicates.
- Task title: `Research gap: <task_intent>`; body links the originating task
  runs and the KB query that returned nothing.
- Queued tasks are picked up by the normal research scheduler. A gap whose
  research resolves produces a new KB entry, which closes the loop on the next
  nightly pass.

## Manual invocation

```bash
agent run curator                 # full nightly pass, right now
agent run curator --stage cluster # single stage
agent run curator --dry-run       # report intended changes, write nothing
```

## Configuration

| Key | Default | Meaning |
| --- | --- | --- |
| `curator.similarity_threshold` | `0.85` | Signature cosine threshold for clustering |
| `curator.promote_min_hits` | `3` | Retrievals required before promotion |
| `curator.stale_after` | `30d` | Inactivity before demotion to `stale` |
| `curator.digest_time` | `02:30` | Digest emission, after clustering/merge |
| `curator.queue_gaps` | `true` | Auto-queue gaps as research tasks |
```