#!/usr/bin/env python3
"""kb -- knowledge-base CLI (search / add / list / promote / retire / stats /
prune / export / distill / query).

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
        entry embeddings when an embedder is available. This is the read
        path the task planner calls before every run.

    python -m src.cli kb add <text> --signature <sig> [--kind run_pattern]
                             [--tools a,b] [--tags a,b] [--source <task_id>]
        Append one entry to the store. `<text>` is the rule body,
        `--signature <sig>` pins the prompt signature the entry was
        distilled from, `--kind` picks run_pattern|rule|fact, `--tools`
        and `--tags` take comma-separated lists, and `--source <task_id>`
        records the task the entry came from so provenance survives
        promotion. Entries added this way start as `candidate` with a
        zero hit count.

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
        to `promoted`, an optional `--confidence` prior is stamped onto
        the entry, and the promotion is stamped with the current UTC
        time. Refuses to touch ids that are not on disk.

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
        entries (untouched for more than 30 days).

    python -m src.cli kb prune --older-than 90d [--dry-run]
    python -m src.cli kb prune --stale 30d [--min-confidence 0.3] [--dry-run]
        Drop entries older than the given age. `--dry-run` prints the
        entries that would be removed and writes nothing; without it the
        removal is applied. `--stale` is the alias used by the nightly
        job, and `--min-confidence` additionally drops entries whose
        retrieval confidence never rose above the threshold.

    python -m src.cli kb export --format json [--out <path>]
        Serialise the whole store. `--format json` (the only format today)
        writes a JSON array of entry objects, to `--out` or to stdout.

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

Wiring: `kb query` is called from the agent bootstrap, which takes the
top-3 retrieved entries and injects them into the system prompt under a
`## Prior successful approaches` block before task execution, and logs

Key/value `kb` group: a second, narrower surface over the same store for
callers that think in keys rather than in free text. It is additive to the
commands above and shares the same entry files and index:

    python -m src.cli kb add <kind> <key> <value> [--confidence 0.9]
                             [--source <task_id>]
        Write the keyed entry `<key>` of kind `<kind>` (run_pattern|rule|
        fact) with body `<value>`. `--confidence` stamps a prior in
        [0, 1] and defaults to 0.5; `--source <task_id>` records the task
        the value came from. Re-adding an existing key overwrites the
        value in place, keeps the original id and creation time, and
        resets `last_used_at` to now, so the key namespace is stable.

    python -m src.cli kb get <key>
        Print the entry stored under `<key>` -- kind, value, confidence,
        use count, and last-used timestamp -- or exit non-zero with
        `no such key` when the namespace holds nothing under it.

    python -m src.cli kb search <query> [--k 5]
        Key-and-body search over the same store: `<query>` is matched
        against keys first (exact, then prefix, then substring) and then
        against bodies, returning at most `--k` entries, default 5. Unlike
        `kb query