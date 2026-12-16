## Weekly Consolidation Pass

A single idempotent job runs every Sunday at 03:00 server time and is also invocable by hand.

```cron
# crontab -e
0 3 * * 0  cd /srv/kb && ./kb consolidate >> /var/log/kb/consolidate.log 2>&1
```

Manual run: `kb consolidate [--dry-run] [--since 7d]`

The pass executes four stages in order, then writes one changelog entry.

### 1. Dedupe near-identical entries

- Build a normalized key for every entry: `lower → strip punctuation → collapse whitespace → drop stopwords → sort tokens`.
- Group by normalized key; within each group, compare embeddings pairwise.
- Merge when cosine similarity `>= 0.92`.
- Merge policy: keep the older `created_at` as `first_seen`, keep the higher-confidence text as body, union `tags` and `sources`, set `merged_from = [ids]`, sum `hit_count`, and delete the losers (moved to `archive/`, not dropped).

### 2. Confidence decay + archival

- Every entry that has not been hit in the last 30 days loses `0.05` confidence:
  `confidence = max(0, confidence - 0.05 * floor(days_since_last_hit / 30))`
- Entries falling below `0.2` are archived: moved to `data/kb_archive/<year>.jsonl`, removed from the live index, and recorded in the changelog with their final confidence and last-hit date.
- Archived entries remain retrievable via `kb search --archived`.

### 3. Promotion to the pinned `core` section

- Any live entry with `hit_count >= 5` is promoted into `data/kb_core.md`.
- The `core` section is injected verbatim into every system prompt, above the retrieved context, capped at 40 entries / 2,000 tokens (highest `hit_count` first; overflow stays in the live index).
- Demotion is automatic: a core entry that decays below `0.35` or goes 90 days without a hit is removed from `core` on the next pass.

### 4. Changelog

Append to `data/kb_changelog.md` (never rewrite in place):

```markdown
## 2025-06-15T03:00Z — weekly consolidate
- additions: 12
- merges: 4 (e.g. #1182 <- #1190 sim 0.96, #1204 <- #1207 sim 0.93)
- archivals: 3 (e.g. #0931 conf 0.18, last hit 2025-03-02)
- promotions: 2 (#0442 hit_count 7, #0518 hit_count 5)
- demotions: 1 (#0777 conf 0.31)
- net live entries: 1,284 -> 1,289
```

Failures abort before any write; the pass is transactional over the index and changelog, and `--dry-run` prints the planned diff without touching either.