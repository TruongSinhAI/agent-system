# Curator

Nightly maintenance agent for the knowledge base (KB). Runs after the daily task
cycle, clusters the day's knowledge entries by `task_type`, detects the most
frequently repeated tool sequences, and turns each into a candidate playbook — a
parameterized, reusable procedure written to `knowledge/playbooks/<task_type>.md`.
It also flags anomalies (successful entries that ran far slower than their peers)
and opens a review item for each, then logs a one-line digest and appends it to
the daily summary.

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
digest can report them.

### 1. Cluster the day's entries by `task_type`

Knowledge entries written since the previous run are grouped by their
`task_type` field. No similarity model is involved; the grouping key is the
entry's own task type, computed once at write time.

```bash
curator cluster --window 24h --dry-run   # preview clusters, write nothing
curator cluster --window 24h             # materialize clusters
```

- Window is `[now - 24h, now)` on `created_at`; entries older than the window
  are ignored for playbook generation but still considered for anomaly checks.
- Clusters are recorded as `cluster_id` on each member entry; the clustering
  step is a full recompute, so stale cluster links never survive a run.
- Entries with `task_type: null` form no cluster and are skipped.

### 2. Detect the top 5 tool sequences

Within each cluster, the ordered list of tools invoked by an entry is normalized
(arguments stripped, repeats collapsed) into a sequence signature. Signatures are
counted across the window and the **top 5 highest-frequency sequences overall**
are selected as playbook candidates.

```bash
curator sequences --top 5 --window 24h --dry-run
curator sequences --top 5 --window 24h
```

- Ties at the 5th position are broken by mean latency (slowest first), then by
  most recent occurrence.
- Sequences with a single occurrence are never selected.
- The selected signatures and their counts are stored as run metrics for the
  digest.

### 3. Generate candidate playbooks

For each selected sequence, a candidate playbook is written to
`knowledge/playbooks/<task_type>.md`, overwriting any prior candidate for that
task type.

```bash
curator playbooks --write --dry-run
curator playbooks --write
```

- **Playbook shape:** a title, the `task_type`, the parameterized tool sequence
  (arguments replaced by `<param>` placeholders with observed values listed as
  examples), the occurrence count, the median latency, and a provenance list of
  contributing `entry_id`s.
- **Rule identity:** playbooks are keyed by `task_type`. Re-running the curator
  updates the existing file in place rather than appending a second copy; the
  update notes `supersedes` and keeps the prior wording under a
  `superseded_by` block.
- Contributing entries are tagged `playbook: <task_type>` and their `outcome` is
  left as-is (playbook generation does not rewrite entry outcome).
- Task types with a selected sequence but fewer than 2 contributing entries are
  skipped and counted as `thin` in the digest.

### 4. Flag anomalies and open review items

An entry is an anomaly when it has **`outcome: success`** and its **latency is
greater than 2x the median latency of its cluster**.

```bash
curator anomalies --factor 2 --dry-run
curator anomalies --factor 2 --open
```

- Each anomaly opens one review item in `reviews/pending.md`: the `entry_id`,
  its `task_type`, the observed latency, the cluster median, and the tool
  sequence.
- Review items are idempotent per `entry_id`; a second run over the same entry
  updates the existing item rather than duplicating it.
- Excluded from this step: entries with `outcome: pinned`, and entries already
  referenced by an open review item.

### 5. Log the digest

```bash
curator digest --date today
```

A single line is appended to `logs/curator.log`:

```
2024-01-01T02:00:00 curator clusters=14 seqs=5 playbooks=3 anomalies=2 reviews=2
```

The same line is appended to the daily summary, and the full digest is written to
`reports/daily_digest.md` covering the completed run:

| Section | Contents |
| --- | --- |
| **Top intents** | Highest-occurrence `task_type` clusters, with entry counts and mean latency |
| **Top sequences** | The 5 selected tool sequences, with occurrence counts and task types |
| **Playbooks** | Candidate playbooks written or updated under `knowledge/playbooks/` |
| **Anomalies** | Entries with `outcome: success` and latency > 2x cluster median, with review item paths |

`curator digest --date <YYYY-MM-DD>` re-renders any past digest from stored run
metrics.

## Manual invocation

```bash
curator run --nightly                   # full nightly pass, right now
curator run --nightly --stage playbooks # single stage
curator run --nightly --dry-run         # report intended changes, write nothing
```

## Configuration

| Key | Default | Meaning |
| --- | --- | --- |
| `curator.window` | `24h` | Lookback window for clustering |
| `curator.cluster_by` | `task_type` | Grouping key for clustering |
| `curator.top_sequences` | `5` | Number of tool sequences selected as candidates |
| `curator.playbooks_path` | `knowledge/playbooks/` | Destination for candidate playbooks |
| `curator.anomaly_latency_factor` | `2` | Multiple of cluster median that flags an anomaly |
| `curator.reviews_path` | `reviews/pending.md` | Destination for opened review items |
| `curator.log_path` | `logs/curator.log` | One-line digest log destination |
| `curator.digest_path` | `reports/daily_digest.md` | Human-readable digest destination |