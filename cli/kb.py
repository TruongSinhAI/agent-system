kb.py — Knowledge Base CLI and Distiller Integration

Provides the `agent kb` command group used to author, curate, retrieve from and
measure the local playbook knowledge base that the task distiller writes to,
plus the hooks that surface knowledge utilization in the planner and the daily
report. The group is registered as a subparser on the root parser in
cli/main.py, so every verb is reachable as `python -m cli.main kb <verb>`
(and equivalently as `agent kb <verb>`); each verb inherits the shared
`--json` / `--quiet` output flags from the root parser.

The group is first-class rather than a set of loose helpers: retrieval
(`kb search`), inspection (`kb list`), measurement (`kb stats`), curation
(`kb promote`, `kb decay`, `kb prune`), exchange (`kb export`) and the
distillation pipeline itself all live behind this one parser. Records
accumulated by the distiller are clustered by intent and promoted into
reusable playbooks by `kb distill`, held for human sign-off in `kb review`,
previewable with `kb recall`, cleaned up by `kb decay` and `kb prune`, and
summarised — including coverage — by `kb stats`. `kb distill` is wired into
the nightly cron alongside the daily report job
(`python -m cli.main kb distill --window 7d --min-support 3`), so candidate
playbooks accumulate between manual review passes and the coverage figure in
`kb stats` is fresh every morning.

Every entry carries an `access_count` field, incremented on each retrieval hit
(whether the hit came from `kb search`, `kb recall` or the planner's
injection pass). `hit_count` is retained as a deprecated alias for
`access_count` so existing reports keep working; `kb list`, `kb stats` and
`kb decay` all read the canonical field.

CLI surface:

    kb add <key> --content <text> [--tags a,b] [--confidence 0.9]
                                 insert or replace a single curated entry: the
                                 content is embedded with the same encoder used
                                 at write time, the comma-separated --tags list
                                 is normalised and stored for FTS5 keyword
                                 matching, and the supplied --confidence
                                 (default 0.9, validated to the 0.0–1.0 range)
                                 seeds the entry's retrieval weight. Re-adding
                                 an existing key updates content, tags and
                                 confidence in place and re-indexes the entry,
                                 so access_count and the last-used timestamp
                                 survive the update
    kb search <query> [--top-k 5] [--min-score 0.75]
                                 semantic retrieval over the knowledge base and
                                 the canonical entry point for "find me the
                                 lessons that look like this". The query is
                                 embedded with the same encoder used at write
                                 time, scored by cosine similarity against the
                                 persisted entry vectors, and fused with FTS5
                                 keyword scoring so that exact key/tag hits are
                                 not lost to embedding drift. Every hit prints
                                 its raw embedding similarity score next to the
                                 fused score, along with its tier, confidence,
                                 access_count and last-used timestamp, so an
                                 operator can tune the 0.75 retrieval threshold
                                 empirically; hits below --min-score are dropped
                                 and the --top-k (default 5) highest-scoring
                                 matches are printed. Each returned hit bumps
                                 the entry's access_count and refreshes its
                                 last-used timestamp. --limit is accepted as a
                                 deprecated alias for --top-k
    kb recall --query <text> [--type <task_type>] [--top-k 5]
                                 the retrieval path the task runner actually
                                 uses, exposed for inspection: embeds --query
                                 with the write-time encoder, restricts the
                                 candidate set to --type when supplied, and
                                 returns the top-k entries as
                                 (id, key, score) triples so an operator can
                                 see exactly which playbooks a task will be
                                 handed and how strongly each one matched
    kb list [--sort by_frequency|by_recency|by_success_rate] [--limit 20]
                                 browse the live entries without a query: the
                                 result set is ordered by --sort — access_count
                                 descending (by_frequency, the default),
                                 last-used descending (by_recency), or success
                                 rate descending (by_success_rate) — and
                                 truncated to --limit (default 20), printing
                                 each entry's key, tags, confidence,
                                 access_count, success rate and last