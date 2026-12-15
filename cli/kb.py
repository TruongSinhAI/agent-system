kb.py — Knowledge Base CLI and Distiller Integration

Provides the `agent kb` command group used to browse, curate, archive and
measure the local playbook knowledge base that the task distiller writes to,
plus the hooks that surface knowledge utilization in the planner and the daily
report.

CLI surface:

    kb add <key> <content> [--tags a,b,c]
                                 insert a human-authored entry into the store
                                 under the given key, tagged and stamped as a
                                 canonical (human-verified) entry
    kb search <query> [--limit N]
                                 hybrid retrieval over the knowledge base:
                                 FTS5 keyword scoring and dense embedding
                                 similarity are fused, and the top-N matches
                                 (default 5) are returned with their confidence
                                 scores
    kb list [--tag <tag>] [--sort hits]
                                 enumerate entries, optionally filtered to a
                                 single tag and sorted by retrieval hit count
                                 instead of recency
    kb promote <id>               promote an auto-extracted candidate into a
                                 human-verified entry, boosting its retrieval
                                 weight; verified entries are exempt from
                                 pruning
    kb prune --stale-days 90      archive entries that have not been retrieved
                                 within the staleness window and that still
                                 have 0 retrieval hits
    kb stats                      entry count, tag distribution, top-hit
                                 entries, and average entry age

All commands read and write the same SQLite FTS5 store the auto-extractor uses
(`AGENT_KB_PATH`, defaulting to `~/.agent/knowledge_base.db`), so CLI-authored
and machine-authored entries live in one namespace and share one index. Entries
carry a key, a body, a set of tags, a confidence in `[0, 1]`, a retrieval hit
count, an insertion timestamp and a lifecycle state: candidates are
auto-distilled and eligible for `kb prune`, while canonical entries are
human-verified (produced by `kb add` or `kb promote`) and are never archived.

The group is registered in the main argparse entrypoint via
`register_kb_commands(subparsers)` (a thin `register(app)` shim is provided for
click-based entrypoints), so the surface is reachable as
`agent kb <subcommand>`.

`kb search` is also wired into the planner: `install_planner_retrieval()`
attaches a retrieval step to the task planner so the top-3 matching entries are
injected into the task prompt automatically whenever the fused similarity score
exceeds 0.80. Below that floor the planner runs unaided, and every injection is
recorded as a retrieval hit so `kb stats` can report which entries actually
earn their keep.