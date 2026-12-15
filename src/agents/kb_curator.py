# Nightly Knowledge Curator

A scheduled agent runs nightly over the knowledge base and performs four jobs.

## 1. Score every knowledge entry

For each entry in the knowledge base, compute a freshness score from two fields:

- `use_count` — total times the entry has been applied.
- `last_used_at` — timestamp of the most recent application.

Entries with a high `use_count` and a recent `last_used_at` are treated as live and kept. Entries with a low `use_count` and a stale `last_used_at` are candidates for archiving.

## 2. Archive stale entries

Any entry whose `last_used_at` is older than 30 days is moved out of the active knowledge base and appended to `knowledge/archive.jsonl`. Each archived line retains the full original entry plus the archive timestamp and the reason (`unused_for_30_days`). Archived entries are removed from the active set so they no longer surface in retrieval.

## 3. Detect contradictions

Compare the playbooks against observed traces. Where a playbook's stated behavior disagrees with what the traces actually show, record the contradiction in `knowledge/conflicts.md`, writing both variants side by side:

```
## <entry id / topic>

playbook variant:  <what the playbook says>
observed variant:  <what the traces show>

source traces: <trace ids>
first seen: <date>
```

Contradictions are never auto-resolved; both variants are preserved until a human picks one.

## 4. Emit the daily digest

After scoring, archiving, and conflict detection, write one paragraph to `logs/kb_digest.md` summarizing the run: how many entries were added, how many were archived and why, and which entries conflicted. The digest is appended, one paragraph per night, so the log reads as a running history of knowledge-base churn.