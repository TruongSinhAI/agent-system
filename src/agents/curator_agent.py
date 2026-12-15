# Curator

Nightly maintenance agent for the knowledge base (KB). Runs after the daily task
cycle, clusters the day's knowledge entries by intent-hash, promotes recurring
high-quality clusters into curated rules, demotes weak or aged entries, and
writes a human-readable digest of what the system learned — and what it keeps
seeing without resolving it.

## Schedule

Registered as a nightly job via cron:

```bash
curator schedule add --cron '0 3 * * *'
```

- **Agent:** `curator`
- **Cron:** `0 3 * * *` (03:00 local, daily)
- **CLI:** `curator run --nightly`
- **Idempotency:** the job takes a `kb` write lock for its run; a second
  invocation while a run holds the lock exits `0` and logs `skipped: lock held`.
- **Timeout:** 30 minutes hard kill; partial runs are resumable via
  `curator run --nightly --resume`.

## Nightly pass

Each run executes four stages in order. Every stage is logged and counted so the
digest can report them.

### 1. Cluster the day's entries by `intent-hash`

Knowledge entries written since the previous run are grouped by their
`intent_hash` field — a stable hash of the entry's normalized intent string. No
similarity model is involved; the grouping key is computed once at write time.

```bash
curator cluster --window 24h --dry-run   # preview clusters, write nothing
curator cluster --window 24h             # materialize clusters
```

- Window is `[now - 24h, now)` on `created_at`; entries older than the window
  are ignored for promotion but still considered for demotion.
- Clusters are recorded as `cluster_id` on each member entry; the clustering
  step is a full recompute, so stale cluster links never survive a run.
- Entries with `intent_hash: null` form no cluster and are skipped.

### 2. Promote clusters into `config/rules/learned.yaml`

A cluster is promoted when it has **at least 3 occurrences** and its
**aggregate quality is >= 0.8**. Promotion appends one curated rule to
`config/rules/learned.yaml`.

```bash
curator promote --min-occurrences 3 --min-quality 0.8 --dry-run
curator promote --min-occurrences 3 --min-quality 0.8
```

- **Rule shape:** an `id`, a one-line statement of the pattern, the concrete
  steps observed across the cluster, the `intent_hash` it was derived from, and
  a provenance list of contributing `entry_id`s.
- **Rule identity:** rules are keyed by `rule:<intent_hash>`. Re-running the
  curator updates an existing rule in place rather than appending a second
  copy; the update notes `supersedes` and keeps the prior wording under a
  `superseded_by` block.
- Contributing entries are tagged `promoted_into: <rule_id>` and their
  `quality` is left as-is (promotion does not rewrite entry quality).
- Clusters that meet the occurrence count but fall below `0.8` quality are left
  untouched and counted as `low_quality` in the digest.

### 3. Demote weak or aged entries

Any knowledge entry with **quality < 0.5** or **age > 30 days** is a demotion
candidate.

```bash
curator demote --max-quality 0.5 --older-than 30d --dry-run
curator demote --max-quality 0.5 --older-than 30d --archive-after 90d
```

- **Demotion:** qualifying entries move to `state: stale`. Stale entries remain
  retrievable; they are ranked below fresh entries and flagged in retrieval
  output.
- **Archive:** entries idle for 90 days (configurable) move from `stale` to
  `state: archived` and are excluded from default retrieval and from clustering.
- Excluded from both steps: entries with `quality: pinned`, entries promoted
  into a rule in stage 2, and entries referenced by an open research task.

### 4. Emit the daily digest

```bash
curator digest --date today
```

The digest is written to `reports/daily_digest.md` and covers the completed run:

| Section | Contents |
| --- | --- |
| **Top intents** | Highest-occurrence `intent_hash` clusters, with entry counts and mean quality |
| **Slowest classes** | Task classes with the highest mean/p95 execution time observed in the window |
| **Promoted rules** | Rules added or updated in `config/rules/learned.yaml`, with contributing entries |
| **Unresolved repeats** | Clusters seen on consecutive nights that crossed the occurrence bar but never reached `0.8` quality, or that were demoted while still recurring |

`curator digest --date <YYYY-MM-DD>` re-renders any past digest from stored run
metrics.

## Manual invocation

```bash
curator run --nightly                   # full nightly pass, right now
curator run --nightly --stage promote   # single stage
curator run --nightly --dry-run         # report intended changes, write nothing
```

## Configuration

| Key | Default | Meaning |
| --- | --- | --- |
| `curator.window` | `24h` | Lookback window for clustering |
| `curator.cluster_by` | `intent_hash` | Grouping key for clustering |
| `curator.promote_min_occurrences` | `3` | Occurrences required to promote a cluster |
| `curator.promote_min_quality` | `0.8` | Aggregate quality required to promote a cluster |
| `curator.rules_path` | `config/rules/learned.yaml` | Destination for curated rules |
| `curator.demote_max_quality` | `0.5` | Quality below which an entry is demoted |
| `curator.demote_older_than` | `30d` | Age beyond which an entry is demoted |
| `curator.archive_after` | `90d` | Inactivity before archive |
| `curator.digest_path` | `reports/daily_digest.md` | Human-readable digest destination |