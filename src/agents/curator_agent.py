# Curator

Weekly maintenance agent for the knowledge base (KB). Runs once a week, reads
`knowledge/base.jsonl` and `knowledge/patterns.md`, dedupes lessons, scores
every entry, archives the dead ones, and writes a report. The agent is a
scheduled job and is invoked by `kb curate`.

## Schedule

Registered as a weekly job via cron:

```bash
kb curate schedule add --cron '0 3 * * 0'
```

- **Agent:** `curator`
- **Cron:** `0 3 * * 0` (03:00 local, every Sunday)
- **CLI:** `kb curate --weekly`
- **Inputs:** `knowledge/base.jsonl`, `knowledge/patterns.md`
- **Outputs:** `knowledge/KB_REPORT.md`, `knowledge/archive.jsonl`
- **Idempotency:** the job takes a `kb` write lock for its run; a second
  invocation while a run holds the lock exits `0` and logs `skipped: lock held`.
- **Timeout:** 30 minutes hard kill; partial runs are resumable via
  `kb curate --weekly --resume`.

## Weekly pass

Each run executes four stages in order. Every stage is logged and counted so the
report can state them.

### 1. Dedupe lessons by embedding similarity

Lessons in `knowledge/base.jsonl` are embedded and compared pairwise. Any pair
with cosine similarity **> 0.92** is merged into a single entry: the surviving
entry keeps the higher-quality text, and `support_count` is incremented by the
number of merged-away entries.

```bash
kb curate dedupe --threshold 0.92 --dry-run   # preview merges, write nothing
kb curate dedupe --threshold 0.92             # apply merges
```

- Merged-away entries are removed from `base.jsonl` in the same write.
- Dedupe is a full recompute, so stale merge links never survive a run.
- `patterns.md` is rewritten so each merged lesson appears once.

### 2. Score every entry

Every surviving entry is scored:

```
confidence = min(1, support_count / 10) * recency_decay(days_since_last_seen / 90)
```

- `support_count` is the number of contributing task traces behind the entry.
- `recency_decay` is a monotone decay over the normalized age
  `days_since_last_seen / 90`; an entry seen today decays to `1`, an entry not
  seen in 90 days or more decays toward `0`.
- `confidence` is written back onto the entry in `knowledge/base.jsonl`.

### 3. Archive dead entries

An entry is archived when **both** conditions hold:

- `confidence < 0.2`, and
- no hit in the last 90 days.

Archived entries are appended to `knowledge/archive.jsonl` and removed from
`knowledge/base.jsonl`.

```bash
kb curate archive --min-confidence 0.2 --idle-days 90 --dry-run
kb curate archive --min-confidence 0.2 --idle-days 90
```

- Archiving is append-only; an archived entry is never re-promoted by a run.
- The archive is never compacted by the run.

### 4. Emit the report

`knowledge/KB_REPORT.md` is regenerated on every run and contains:

- **Entry count** — live entries in `knowledge/base.jsonl` after dedupe and
  archive.
- **Average confidence** — mean `confidence` across live entries.
- **Top-10 highest-confidence patterns** — ranked by `confidence`, each with its
  `support_count` and `days_since_last_seen`.
- **Gaps** — task types with **> 20 occurrences** in the window and **zero
  promoted patterns**, listed one per line with the occurrence count.

The run then prints the report path and the gap count to stdout:

```
knowledge/KB_REPORT.md
gaps=7
```

## Report shape

```markdown
# KB Report — 2024-01-07

- entries: 214
- avg_confidence: 0.61

## Top 10 by confidence
1. deploy_rollback — conf 0.94 — support 12 — last seen 3d
2. db_index_rebuild — conf 0.91 — support 11 — last seen 6d
...

## Gaps
- log_rotate: 34 occurrences, 0 promoted patterns
- cert_renew: 27 occurrences, 0 promoted patterns
```

## Manual runs

```bash
kb curate --weekly                 # full weekly pass
kb curate --weekly --dry-run       # report what would change, write nothing
kb curate --weekly --resume        # continue an interrupted run
kb curate report --show            # print knowledge/KB_REPORT.md
```

- A manual run takes the same `kb` write lock and produces the same outputs as
  the scheduled run.
- The report path and gap count are always printed to stdout, on success and on
  `--dry-run`.