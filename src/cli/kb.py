#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base built on a JSONL store
(`knowledge/entries.jsonl`).

Command groups
--------------
kb search <query> [--k 5] [--category X]
    BM25 retrieval over the entry corpus, optionally blended with a
    lightweight embedding similarity score (hybrid retrieval).

kb add <category> --text "..."
    Append a new entry.

kb promote <entry_id> --confidence 0.9
    Bump the confidence of an existing entry.

kb prune --below-confidence 0.3 --older-than 30d
    Remove weak and/or stale entries.

kb stats
    Print a formatted table: entry count, hit rate, top categories.

kb search "<query>" [--top-k 5] [--domain <d>]
    Hybrid retrieval (semantic embedding similarity blended with keyword
    BM25) over the entry corpus, optionally restricted to one domain.
    Renders the matched signature, its procedure steps, and hit_count.

kb ingest --file <path> --domain <d>
    Manually inject entries from a markdown or JSON file. Markdown files
    are split on headings (each `##`/`###` heading becomes an entry whose
    body lines become its procedure steps); JSON files may contain a list
    of entry objects or an `{"entries": [...]}` mapping.

kb promote <entry_id> --score <float>
    Mark a retrieved entry as validated. A validated entry gets its
    retrieval score clamped to at least the given value, which boosts its
    rank on subsequent searches.

kb stats
    Report the entry count, the top-10 most-hit signatures, and stale
    entries that have not been retrieved for 30 days.

kb system kb <subcommand>
    Administrative view over the same store, grouped under `system`:

    kb system kb list [--task-type STR]
                      [--sort by_occurrences|by_success_rate|by_recency]
        List entries, filtered by task type (category) and sorted by
        occurrences (retrieval hits), success rate, or recency.

    kb system kb search <query> [--top-k N]
        Retrieval-only view of the normal

kb <subcommand>
    Knowledge-base command group, registered in the main CLI entrypoint
    alongside the existing commands. Every subcommand accepts `--json`
    so it can be scripted; the default output is human-readable.

    kb stats [--json]
        Entry count, growth per day, coverage broken down by task_type,
        the top-N most-reused patterns, and a staleness report.

    kb search "<query>" [--limit 10] [--json]
        Semantic search over the KB. Prints a relevance score per hit and
        the full trajectory (steps, observations, and outcome) for each
        match.

    kb ingest --file <path> [--tags a,b] [--json]
        Manual curation of external documents or notes into the KB.
        Markdown files are split on headings; JSON files may hold a list
        of entries or an `{"entries": [...]}` mapping. Tags are applied
        to every entry created from the file.

    kb prune [--below-success 0.5] [--older-than 30d]
             [--dry-run] [--apply] [--json]
        Retire low-performing or stale entries. `--dry-run` previews what
        would be retired; `--apply` commits the retirement to the store.

kb <subcommand>
    Tier-aware management command group for the knowledge base. Entries
    live in one of three tiers -- `working`, `verified`, and `archived` --
    and every subcommand accepts `--json` for scripting; the default
    output is a human-readable table.

    kb list [--task-type X] [--sort used_count|score|recent] [--limit N]
        List entries, optionally filtered by task type and sorted by how
        often they have been reused, by their current score, or by
        recency. Prints id, tier, task type, signature, and usage count.

    kb show <id>
        Print the full entry, including its `plan_steps` and `artifacts`,
        along with tier, score, hit count, and last-retrieved timestamp.

    kb promote <id>
        Move an entry up one tier (working -> verified -> archived is not
        a promotion path; promotion stops at the highest tier).

    kb demote <id>
        Move an entry down one tier, typically to demote noisy or
        superseded patterns out of the active retrieval pool.

    kb merge <id1> <id2>
        Consolidate two duplicate entries into one. The surviving entry
        keeps the higher score, sums the usage/hit counters, and unions
        the plan steps and artifacts of both inputs.

    kb prune --unused-days 30
        Archive entries that have not been retrieved for the given number
        of days. Archived entries stay in the store but drop out of
        default retrieval.

    kb stats
        Print total entry count, the tier distribution, the top-10 most
        reused patterns, and the retrieval hit rate.

    kb serve [--host 127.0.0.1] [--port 7777]
        Back the dashboard widget with a read-only JSON API served on
        localhost:7777. Exposes `/entries`, `/entries/<id>`, `/stats`,
        and `/search?q=...`; it never mutates the store.

kb <subcommand>
    Knowledge-base command group with four subcommands. Every subcommand
    accepts `--format json` so the dashboard and other agents can consume
    the results programmatically; the default output is human-readable.

    kb status
        Entry count, growth rate over the last 7 and 30 days, the top-10
        most reused entries, and the stale entries that have gone unused
        for more than 30 days.

        kb status --format json

    kb search "<query>" --top-k 5
        Ranked retrieval over the KB. Each hit carries its similarity
        score plus the source task IDs it was distilled from, so every
        result is auditable back to the trajectories that produced it.

        kb search "how do I retry a flaky deploy" --top-k 5 --format json

    kb distill --since 7d [--dry-run]
        Batch backfill distillation over historical traces, seeding the KB
        immediately instead of waiting for the nightly job. `--dry-run`
        reports what would be distilled without writing anything.

        kb distill --since 7d --dry-run --format json

    kb prune --unused-days 60 --dry-run
        Retire entries that have not been retrieved in 60 days. `--dry-run`
        previews the retirement; without it, the changes are committed to
        the store.

        kb prune --unused-days 60 --dry-run --format json

kb <subcommand>
    Knowledge-base command group: five subcommands for searching,
    curating, and pruning the heuristics store. Retrieval is hybrid --
    lexical BM25 blended with embedding similarity -- so short queries
    still match entries that phrase things differently.

    kb search "<query>" --top-k 5
        Hybrid BM25 + embedding retrieval over the KB. Prints the top
        entries with their confidence and use_count so it is obvious
        which heuristics are both well-validated and well-worn.

        kb search "how do I rotate credentials safely" --top-k 5

    kb add --text "..." --tags a,b
        Add a new heuristic by hand. `--tags` accepts a comma-separated
        list that is stored on the entry for later filtering.

        kb add --text "Re-run the migration once before failing" --tags db,migrations

    kb stats
        Entry count, growth rate, the top-10 most-reused heuristics, and
        the stale entries that have gone unused for more than 30 days.

       

kb <subcommand>
    Knowledge-base command group with four subcommands for inspecting,
    querying, seeding, and snapshotting the store. `kb stats` is also
    wired into the daily summary command, so knowledge growth is reported
    alongside the task counts.

    kb stats
        Total entry count, entries added today and this week, the top 10
        most-retrieved topics, orphan entries that have never been
        retrieved, and the average entry age.

        kb stats

    kb search <query> --limit N
        Manual retrieval that prints each match with its score, for
        debugging what an agent would have seen for the same query.

        kb search "retry flaky deploy" --limit 10

    kb add <topic> --content <text> --tags a,b
        Seed an entry by hand under a named topic. `--tags` takes a
        comma-separated list stored on the entry for later