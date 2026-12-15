kb.py — Knowledge Base CLI and Distiller Integration

Provides the `agent kb` command group used to browse, curate, prune and
measure the local playbook knowledge base that the task distiller writes to,
plus the hook that surfaces knowledge utilization in the daily report.

CLI surface:

    kb list [--min-count N] [--sort success_count|last_used]
                                 browse distilled playbooks, optionally
                                 filtered to those reused at least N times
    kb show <id>                 print a full playbook with its step sequence
    kb promote <task_id>         manually curate a specific successful task
                                 into the knowledge base as a tier-1
                                 (human-verified) entry
    kb prune --older-than 90d --min-count 1
                                 evict stale, low-use entries; tier-1 entries
                                 are never evicted
    kb search "<query>" [--type TASK_TYPE] [--limit N]
                                 manual retrieval over the knowledge base;
                                 results are ranked by tf-idf cosine
                                 similarity and printed with their score
    kb add --type X --content "..." --tags a,b
                                 manually curate an entry without going
                                 through a completed task
    kb stats [--json]            entry count, tier distribution, reuse rate,
                                 7/30-day growth, top-10 tags by frequency and
                                 the 10 most-duplicated signatures
    kb export --format markdown|json
                                 dump the store as a readable markdown digest
                                 or a portable json document

All commands read and write the same store the distiller uses
(`AGENT_KB_PATH`, defaulting to `~/.agent/knowledge_base.json`). Entries carry
a tier: tier-1 entries are human-verified (produced by `kb promote` or
`kb add`) and are protected from `kb prune`, while tier-2 entries are
auto-distilled candidates that the distiller may still refresh from a later
run.

The group is registered in the main argparse entrypoint via
`register_kb_commands(subparsers)` (a thin `register(app)` shim is provided for
click-based entrypoints), so the surface is reachable as
`agent kb <subcommand>`.

`kb search` is also wired into the agent prompt builder: `install_prompt_builder()`
attaches a preprocessor that