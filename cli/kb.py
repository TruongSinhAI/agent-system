kb.py — Knowledge Base CLI and Distiller Integration

Provides the `agent kb` command group used to browse, curate, prune and
measure the local playbook knowledge base that the task distiller writes to,
plus the hook that surfaces knowledge utilization in the daily report.

CLI surface:

    kb list [--kind lesson|rule|snippet] [--stale]
            [--sort last_used_at|success_count] [--min-count N]
                                 browse distilled entries, optionally
                                 filtered to a single kind or to those reused
                                 at least N times, and optionally restricted
                                 to entries the distiller has marked stale
                                 (never reused within their TTL window)
    kb show <id>                 print a full entry with its step sequence
    kb search <query> [--kind lesson|rule|snippet] [--min-confidence 0.5]
                                 manual retrieval over the knowledge base;
                                 results are ranked by tf-idf cosine
                                 similarity and printed with their score,
                                 limited to entries at or above the given
                                 confidence floor
    kb promote <id> --confidence 0.9
                                 manually curate a specific entry into the
                                 knowledge base as a tier-1 (human-verified)
                                 entry, stamping it with the supplied
                                 confidence
    kb demote <id>               drop a tier-1 entry back into the
                                 auto-distilled tier-2 pool, making it
                                 eligible for `kb gc` again
    kb stats [--json]            entry counts by kind, average confidence,
                                 the top-10 most reused entries, and the
                                 zero-hit count (entries never retrieved)
    kb gc --ttl-days 90          evict stale, low-use entries older than the
                                 TTL; tier-1 entries are never evicted
    kb export --format markdown|json
                                 dump the store as a readable markdown digest
                                 or a portable json document

All commands read and write the same store the distiller uses
(`AGENT_KB_PATH`, defaulting to `~/.agent/knowledge_base.json`). Entries carry
a kind (`lesson`, `rule` or `snippet`), a confidence in `[0, 1]`, and a tier:
tier-1 entries are human-verified (produced by `kb promote` or `kb add`) and
are protected from `kb gc`, while tier-2 entries are auto-distilled candidates
that the distiller may still refresh from a later run. `kb demote` is the
reverse of `kb promote` and returns an entry to tier-2 so the TTL sweep can
eventually reclaim it.

The group is registered in the main argparse entrypoint via
`register_kb_commands(subparsers)` (a thin `register(app)` shim is provided for
click-based entrypoints), so the surface is reachable as
`agent kb <subcommand>`.

`kb search` is also wired into the agent prompt builder: `install_prompt_builder()`
attaches a preprocessor that

`kb stats` is wired into the daily report: `report_contributions()` is registered
with the daily report builder so knowledge growth — entries added in the last 24
hours broken down by kind, average confidence, top-10 most reused entries, and
the zero-hit count — is rendered alongside task volume in the same section.