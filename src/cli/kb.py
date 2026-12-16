#!/usr/bin/env python3
"""kb -- knowledge-base CLI (search / add / list / promote / retire / stats /
prune / export / distill / query / ingest / harvest / consolidate).

The `kb` group exposes the subcommands used both by operators and by the
agent runtime, all over the entry tree in `kb/entries/`, one JSON file per
entry, plus the compact retrieval index in `kb/base.jsonl`:

    python -m src.cli kb search <query> [--kind run_pattern|rule|fact]
                             [--limit N] [--json]
        Rank the store against `<query>` and return the top-N entries,
        highest score first, each line carrying its `hit_count` and
        `signature`. `--limit` (alias `--top-k`) caps the result set and
        defaults to `TOP_K_DEFAULT`; `--kind` restricts the ranking to one
        entry kind. Ranking is hybrid: a BM25 pass over the indexed fields
        (body, tags, signature, tools) blended with a cosine pass over
        entry embeddings when an embedder is available. Each hit is
        returned with its blended confidence score so the caller can see
        how strong the precedent is. This is the read path the task
        planner calls before every run.

    python -m src.cli kb add <text> --signature <sig> [--kind run_pattern]
                             [--tools a,b] [--tags a,b] [--source <task_id>]
        Append one entry to the store. `<text>` is the rule body,
        `--signature <sig>` pins the prompt signature the entry was
        distilled from, `--kind` picks run_pattern|rule|fact, `--tools`
        and `--tags` take comma-separated lists, and `--source <task_id>`
        records the task the entry came from so provenance survives
        promotion. Entries added this way start as `candidate` with a
        zero hit count.

    python -m src.cli kb add --type procedure --task-type <name> --body '...'
        Operator-shaped write path: `--type` is the entry kind
        (procedure|rule|fact, aliased by `--kind`), `--task-type <name>`
        records the task family the entry applies to, and `--body '...'`
        is the rule text. Writes one entry under `kb/entries/` with status
        `candidate`, hit count zero, and a freshly minted id.

    python -m src.cli kb list [--sort occurrences|recent|id] [--kind <kind>]
                             [--limit N]
        List stored entries without querying. `--sort occurrences` orders
        by descending hit count (the default), `--sort recent` by
        descending `updated_at`, and `--sort id` lexicographically by
        entry id. `--limit` caps the listing.

    python -m src.cli kb promote <entry_id> --kind rule [--signature <sig>]
                             [--confidence 0.9]
        Promote a high-hit run pattern into a durable rule: the entry's
        kind is rewritten to `--kind`, its status moves from `candidate`
        to `promoted`, an optional `--confidence` prior (e.g.
        `--confidence 0.9`) is stamped onto the entry, and the promotion
        is stamped with the current UTC time. Refuses to touch ids that
        are not on disk.

    python -m src.cli kb promote --signature <hash> --note "..."
        Hand-write a rule straight from a trace, with no entry to promote.
        `--signature <hash>` is the trace signature the rule is distilled
        from and `--note "..."` is the rule body; the entry is written
        with kind `rule`, status `promoted`, and a hit count of one so the
        hand-authored rule is retrievable immediately.

    python -m src.cli kb retire <entry_id>
        Mark an entry `retired` so it drops out of retrieval and listing
        defaults while its record stays on disk for audit. Idempotent.

    python -m src.cli kb stats
        Print the total entry count, the per-kind breakdown, the top-10
        most-retrieved entries by hit_count, the store-wide hit rate
        (entries with hit_count > 0 over all live entries), and the stale
        entries (untouched for more than 30 days). The same census is
        rendered into the daily report, so the KB's usefulness is visible
        in the operator's normal read rather than hidden behind a command.

    python -m src.cli kb prune --older-than 90d [--dry-run]
    python -m src.cli kb prune --stale 30d [--min-confidence 0.3] [--dry-run]
        Drop entries older than the given age. `--dry-run` prints the
        entries that would be removed and writes nothing; without it the
        removal is applied. `--stale` is the alias used by the nightly
        job, and `--min-confidence` additionally drops entries whose
        retrieval confidence never rose above the threshold.

    python -m src.cli kb export --format json [--out <path>]
    python -m src.cli kb export --format jsonl [--out <path>]
        Serialise the whole store. `--format json` writes a JSON array of
        entry objects; `--format jsonl` writes one entry per line, which
        is the shape `kb/base.jsonl` and the offline reindex jobs expect.
        Both write to `--out` or to stdout.

    python -m src.cli kb distill [--since 7d] [--min-cluster 5]
        Run the clustering/promotion job: bucket the entries created
        inside the `--since` window by (kind, signature, tool-set), keep
        the buckets that reached `--min-cluster` members, and print one
        candidate pattern per surviving bucket with its member count,
        mean hit count, and the signature it would be distilled from.
        Nothing is written; promotion stays a human/agent decision made
        through `kb promote`.

    python -m src.cli kb query <text> [--k 5] [--min-score 0.6]
        Hybrid retrieval over `knowledge_base/entries`: a BM25 pass over
        the indexed fields blended with cosine similarity over stored
        embeddings when an embedder is available. `--k` caps the result
        set at the top-K entries and `--min-score` drops anything scoring
        below the threshold. Prints the ranked entries with their
        `task_signature` and reuse count (hit count) so an operator can
        see at a glance which precedents have actually paid off.

    python -m src.cli kb add --tag <tag> --body <text> [--kind fact]
        Manual entry: writes one entry under `kb/entries/` tagged `<tag>`
        with body `<text>`, status `candidate`, hit count zero, and a
        freshly minted id. This is the operator path for a lesson that was
        never captured from a trace.

    python -m src.cli kb stats [--by-tag] [--by-age] [--by-hits]
        Store census. `--by-tag` groups entries by tag, `--by-age` buckets
        them by age (0-7d, 8-30d, 31-90d, 90d+), and `--by-hits` prints the
        hit-count histogram alongside the top entries by reuse.

    python -m src.cli kb prune --older-than 90d --min-hits 0 [--dry-run]
        Retire unused entries: anything older than `--older-than` whose
        hit count is at or below `--min-hits` is marked `retired` (or
        deleted under `--delete`). `--min-hits 0` is the default, so a
        never-retrieved entry is pruned by default.

Subcommand group added for the operator surface:

    python -m src.cli kb add --text "..." [--tags a,b] [--source <task_id>]
        Write one entry from

Subcommand group added for backfill, pitfall triage, and growth reporting:

    python -m src.cli kb bootstrap --days 30 --limit 500 [--apply]
        Backfill entries from historical task logs using the same
        extractor as auto_capture, so the store is seeded with the
        precedents that were already earned by past runs rather than only
        the ones captured after the fact. `--days 30` is the lookback
        window over the task logs and `--limit 500` caps how many log
        records are fed through the extractor. Bootstrap runs in dry-run
        mode by default: it reports what would be written and touches
        nothing on disk until `--apply` is passed, which commits the new
        entries under `kb/entries/`. Either way it prints a dedup report
        listing the entries skipped as duplicates of