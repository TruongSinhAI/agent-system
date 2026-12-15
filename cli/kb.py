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
    kb prune --stale-days 90      archive entries that have not been retrieved
                                 within the staleness window and that still
                                 have 0 retrieval hits
    kb export --format markdown [--out docs/knowledge/]
                                 dump curated entries as Markdown, one file per
                                 key with YAML front matter, into
                                 docs/knowledge/ (auto-extracted candidates are
                                 never exported)
    kb stats                      entry count, week-over-week growth rate, the
                                 top 10 task signatures by frequency, and the
                                 cache-hit rate

All commands read and write the same SQLite FTS5 store the auto-extractor uses
(`AGENT_KB_PATH`, defaulting to `~/.agent/knowledge_base.db`), so CLI-authored
and machine-authored entries live in one namespace and share one index. Entries
carry a key, a body, a set of tags, a confidence in `[0, 1]`, a retrieval hit
count, a success_count and last-used timestamp recorded against the task
signature that produced them, an insertion timestamp and a lifecycle state:
candidates are auto-distilled and eligible for `kb prune`, while curated entries
are human-reviewed (produced by `kb add` or `kb promote`) and are never archived.

`kb promote` only accepts candidates whose confidence clears the promotion
threshold; `--dry-run` renders the resulting Markdown article the way `kb export`
would write it, so a curator can review the change before it lands.

The group is registered in the main argparse entrypoint via
`register_kb_commands(subparsers)` (a thin `register(app)` shim is provided for
click-based entrypoints), so the surface is reachable as
`agent kb <subcommand>`.

`kb search` is also wired into the planner: `install_planner_retrieval()`
attaches a retrieval step to the task planner so the top-3 matching entries are
injected into the task prompt automatically whenever the fused similarity score
exceeds 0.80. Below that floor the planner runs unaided, and every injection is
recorded as a retrieval hit — along with the task's success or failure — so
`kb stats` can report which entries actually earn their keep.