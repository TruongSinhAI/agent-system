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
    kb search <query> [--limit N]
                                 fuzzy retrieval over the auto-recorded task
                                 signatures: FTS5 keyword scoring and dense
                                 embedding similarity are fused, and the top 5
                                 matches (default, override with --limit) are
                                 printed with each entry's success_count and
                                 last-used timestamp
    kb list [--tag <tag>] [--sort hits]
                                 enumerate entries, optionally filtered to a
                                 single tag and sorted by retrieval hit count
                                 instead of recency
    kb promote <id> [--dry-run]  graduate a high-confidence auto-extracted
                                 candidate into a curated, human-reviewed
                                 knowledge article, boosting its retrieval
                                 weight; curated entries are exempt from
                                 pruning. With --dry-run the diff of the
                                 proposed article (title, front matter, tag
                                 set, confidence bump, retrieval-weight change)
                                 is printed and nothing is written
    kb mine [--since 7d] [--min-cluster 3]
                                 cluster successful task traces by intent
                                 embedding — HDBSCAN when the embeddings
                                 separate cleanly, otherwise simple agglomerative
                                 clustering — rank the clusters by frequency and,
                                 for every cluster holding at least
                                 --min-cluster traces, run a summarization pass
                                 that distils a reusable playbook. Playbooks are
                                 written to data/kb/playbooks/<slug>.md and a
                                 terminal table of
                                 cluster_size | avg_duration | avg_cost |
                                 suggested_name is printed
    kb mine --promote <slug>     move a distilled playbook into the live
                                 retrieval index: the article is parsed, tagged,
                                 stamped as curated (human-reviewed) and
                                 registered in the shared FTS5/embedding index,
                                 so the planner can retrieve it like any other
                                