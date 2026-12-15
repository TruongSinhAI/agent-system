kb.py — Knowledge Base CLI and Distiller Integration

Provides the `agent kb` command group used to browse, curate, archive and
measure the local playbook knowledge base that the task distiller writes to,
plus the hooks that surface knowledge utilization in the planner and the daily
report.

CLI surface:

    kb add <key> <content> [--tags a,b,c]
                                 insert a human-authored entry into the store
                                 under the given key, tagged and stamped as a
                                 curated (human-reviewed) entry
    kb search <query> [--top-k 5] [--min-score 0.7]
                                 on-demand retrieval over the auto-recorded
                                 task signatures: FTS5 keyword scoring and
                                 dense embedding similarity are fused, the
                                 fused score is thresholded at --min-score,
                                 and the --top-k highest-scoring matches
                                 (default 5) are printed with each entry's
                                 tier, success_count and last-used timestamp.
                                 --limit is accepted as a deprecated alias for
                                 --top-k
    kb stats
                                 print knowledge-base health: total entry count
                                 broken down by tier and tag, the growth curve
                                 of entries and retrievals over the trailing
                                 weeks, the top-10 most-retrieved entries with
                                 hit counts and last-used timestamps, and the
                                 stale-entry ratio (entries untouched for 90+
                                 days as a share of live entries)
    kb promote <entry_id> --tier {draft|verified|canonical}
                                 move an entry through the trust ladder:
                                 draft is the unreviewed auto-extracted state
                                 with the lowest retrieval weight, verified
                                 means reviewed once and eligible for planner
                                 injection, and canonical is human-reviewed
                                 authoritative — highest retrieval weight and
                                 exempt from pruning. Promotion recomputes the
                                 entry's confidence and retrieval weight and
                                 re-indexes it in the shared FTS5/embedding
                                 index; demotion is allowed by passing a lower
                                 tier. With --dry-run the proposed diff (tier,
                                 confidence bump, retrieval-weight change) is
                                 printed and nothing is written
    kb export [--format jsonl] [--out <path>]
                                 serialize the store for portability; the
                                 default and only supported format today is
                                 jsonl, one entry per line carrying key,
                                 content, tags, tier, confidence, retrieval
                                 weight, success_count, created/last_used
                                 timestamps and provenance, so a store can be
                                 archived, diffed or re-imported elsewhere
    kb list [--tag <tag>] [--sort hits]
                                 enumerate entries, optionally filtered to a
                                 single tag and sorted by retrieval hit count
                                 instead of recency
    kb mine [--since 7d] [--min-cluster 3]
                                 cluster successful task traces by intent
                                 embedding — HDBSCAN when the embeddings