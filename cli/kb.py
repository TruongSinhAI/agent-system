kb.py — Knowledge Base CLI and Distiller Integration

Provides the `agent kb` command group used to author, curate, retrieve from and
measure the local playbook knowledge base that the task distiller writes to,
plus the hooks that surface knowledge utilization in the planner and the daily
report. The group is registered as a subparser on the root parser in
cli/main.py, so every verb is reachable as `python -m cli.main kb <verb>`
(and equivalently as `agent kb <verb>`); each verb inherits the shared
`--json` / `--quiet` output flags from the root parser.

The group also carries the distillation pipeline itself: records accumulated by
the distiller are clustered by intent and promoted into reusable playbooks by
`kb distill`, held for human sign-off in `kb review`, previewable with
`kb recall`, cleaned up by `kb prune`, and summarised — including coverage —
by `kb stats`. `kb distill` is wired into the nightly cron alongside the daily
report job (`python -m cli.main kb distill --window 7d --min-support 3`), so
candidate playbooks accumulate between manual review passes and the coverage
figure in `kb stats` is fresh every morning.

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
                                 so hit_count and the last-used timestamp
                                 survive the update
    kb search <query> [--top-k 5] [--min-score 0.75]
                                 semantic retrieval over the knowledge base.
                                 The query is embedded with the same encoder
                                 used at write time, scored by cosine
                                 similarity against the persisted entry
                                 vectors, and fused with FTS5 keyword scoring
                                 so that exact key/tag hits are not lost to
                                 embedding drift. Every hit prints its raw
                                 embedding similarity score next to the fused
                                 score, along with its tier, confidence,
                                 hit_count and last-used timestamp, so an
                                 operator can tune the 0.75 retrieval
                                 threshold empirically; hits below --min-score
                                 are dropped and the --top-k (default 5)
                                 highest-scoring matches are printed. --limit
                                 is accepted as a deprecated alias for --top-k
    kb recall --query <text> [--type <task_type>] [--top-k 5]
                                 the retrieval path the task runner actually
                                 uses, exposed for inspection: embeds --query
                                 with the write-time encoder, restricts the
                                 candidate set to --type when supplied, and
                                 returns the top-k entries as
                                 (id, key, score) triples so an operator can
                                 see exactly which playbooks a task will be
                                 handed and how strongly each one matched
    kb list [--sort hits|confidence|recent] [--limit 20]
                                 browse the live entries without a query: the
                                 result set is ordered by --sort (hit_count
                                 descending, confidence descending, or
                                 last-used descending; default hits) and
                                 truncated to --limit (default 20), printing
                                 each entry's key, tags, confidence, hit_count
                                 and last-used timestamp
    kb review [--status pending|approved|rejected] [--limit 20]
                                 list the drafts queue produced by `kb distill`,
                                 oldest first, with each candidate's cluster
                                 size, support, sample task ids and proposed
                                 content
    kb approve <id>
                                 triage a single draft: promote it from the
                                 drafts queue into the live knowledge base,
                                 embed its content, seed confidence from the
                                 cluster's support, and mark the draft
                                 approved so it is skipped by later review
                                 passes
    kb reject <id> --reason <text>
                                 discard a draft and record why. The reason is
                                 stored verbatim on the draft row and surfaced
                                 in `kb stats`, so repeated rejections of the
                                 same cluster shape feed back into the
                                 distiller's support threshold
    kb promote <id> [--confidence <float>] [--to skill]
                                 raise trust in a proven entry. With
                                 --confidence, reweight the entry's retrieval
                                 score in the validated 0.0–1.0 range. With
                                 --to skill, graduate a high-hit entry out of
                                 the knowledge base and into a first-class
                                 reusable skill/agent template: the entry's
                                 content becomes a templated skill definition,
                                 is registered in the skill registry, and is
                                 then injected by name rather than re-retrieved
                                 at similarity time
    kb prune [--stale-days 30] [--min-hits 0] [--dry-run]
                                 archive entries that are no longer earning
                                 their keep: an entry is stale when its
                                 last-used timestamp is older than
                                 --stale-days (default 30) and its hit_count is
                                 at or below --min-hits (default 0, i.e. never
                                 retrieved). Pruned rows are moved to the
                                 archive table rather than deleted, so history
                                 and hit statistics survive; --dry-run reports
                                 the would-be archive set without writing
    kb stats [--window 30d] [--json]
                                 knowledge-base health summary: total live
                                 entry count, coverage as the percentage of
                                 recent task signatures that matched at least
                                 one entry, overall hit rate (tasks with a hit
                                 over tasks run), and average tokens saved per
                                 hit, estimated from the length of the injected
                                 playbook block versus the tokens the planner
                                 would otherwise spend rediscovering the same
                                 procedure. Also reports drafts pending
                                 approval/rejection and the most common
                                 rejection reasons
    kb export [--format json|markdown] [--out <path>]
                                 serialise the knowledge base for backup,
                                 review or sharing outside the agent: json
                                 emits the full record set including vectors
                                 metadata, tags, confidence, hit_count and
                                 last-used timestamp, while markdown renders
                                 the same entries as a readable playbook
                                 document grouped by tag. Defaults to stdout
                                 unless --out is given

Task-runner integration (`--kb-inject`):

The main task runner exposes `--kb-inject` (default ON) and `--no-kb-inject` to
turn it off. When enabled, every task runs a retrieval pass before planning:
the task description is embedded, the top-3 matching entries are fetched using
the same fusion scoring as `kb search`, and their content is prepended to the
system prompt as a `## Proven Playbooks` block. The block is a single fenced
section listing each playbook's key, tags and