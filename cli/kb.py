kb.py — Knowledge Base CLI and Distiller Integration

Provides the `agent kb` command group used to browse, curate, archive and
measure the local playbook knowledge base that the task distiller writes to,
plus the hooks that surface knowledge utilization in the planner and the daily
report.

CLI surface:

    kb search <query>             hybrid retrieval over the knowledge base:
                                 dense embedding similarity and BM25 keyword
                                 scoring are fused, and the top-5 matches are
                                 returned with their confidence scores
    kb add --text <text> --tags <tags> [--confidence 0.9]
                                 add a curated entry directly to the store,
                                 tagged and stamped with the supplied
                                 confidence as a canonical entry
    kb promote <id>               promote a distilled candidate into a
                                 canonical entry after human review; canonical
                                 entries are exempt from pruning
    kb prune --stale-days 30 --unused-threshold 0
                                 archive entries that have not been retrieved
                                 within the staleness window and whose
                                 retrieval hit count is at or below the unused
                                 threshold
    kb stats [--json]             entry count, average confidence, retrieval
                                 hit rate, and the top unused entries

All commands read and write the same store the distiller uses
(`AGENT_KB_PATH`, defaulting to `~/.agent/knowledge_base.json`). Entries carry a
set of tags, a confidence in `[0, 1]`, a retrieval hit count and a lifecycle
state: candidates are auto-distilled and eligible for `kb prune`, while
canonical entries are human-verified (produced by `kb add` or `kb promote`) and
are never archived.

The group is registered in the main argparse entrypoint via
`register_kb_commands(subparsers)` (a thin `register(app)` shim is provided for
click-based entrypoints), so the surface is reachable as
`agent kb <subcommand>`.

`kb search` is also wired into the planner: `install_planner_retrieval()`
attaches a retrieval step to the task planner so the top-3 matching entries are
injected into the task prompt automatically whenever the fused similarity score
exceeds 0.80. Below that floor the planner runs unaided, and every injection is
recorded as a retrieval hit so `kb