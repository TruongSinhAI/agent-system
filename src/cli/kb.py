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

    python -m src.cli kb add --task-id <id> --tags a,b [--body '...']
        Promote a finished task result into curated knowledge by hand:
        `--task-id <id>` stamps the provenance of the task the result came
        from, `--tags a,b` takes the comma-separated tags to file it
        under, and `--body '...'` carries the rule text when it is not
        read from the task record. Writes one entry under `kb/entries/`
        with status `candidate`, hit count zero, and a freshly minted id.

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

    python -m src.cli kb stats [--by-tag] [--by-age] [--by-hits]
        Store census. `--by-tag` groups entries by tag, `--by-age` buckets
        them by age (0-7d, 8-30d, 31-90d, 90d+), and `--by-hits` prints the
        hit-count histogram alongside the top entries by reuse. Also
        reports the growth rate (entries added per day over the trailing
        30 days), the top tags by entry count, and the oldest live entry
        with its age, so an operator can see whether the store is still
        compounding or has gone flat.

    python -m src.cli kb prune --older-than 90d [--dry-run]
    python -m src.cli kb prune --stale 30d [--min-confidence 0.3] [--dry-run]
        Drop entries older than the given age. `--dry-run` prints the
        entries that would be removed and writes nothing; without it the
        removal is applied. `--stale` is the alias used by the nightly
        job, and `--min-confidence` additionally drops entries whose
        retrieval confidence never rose above the threshold.

    python -m src.cli kb export --format json [--out <path>]
    python -m src.cli kb export --format jsonl [--out <path>]
    python -m src.cli kb export --format md [--out <path>]
        Serialise the whole store. `--format json` writes a JSON array of
        entry objects; `--format jsonl` writes one entry per line, which
        is the shape `kb/base.jsonl` and the offline reindex jobs expect;
        `--format md` renders a Markdown reference document with one
        section per entry kind and each entry as a headed block carrying
        its signature, tags, hit count, and body, so the KB can be pasted

    python -m src.cli kb search <query>

The `kb` command group is the operator-facing surface over the knowledge
store. It exposes four subcommands:

    python -m src.cli kb search <query>
        Rank the store against `<query>` and print the top 5 hits.
        Matching is BM25 over the indexed fields with a substring
        fallback, so a literal phrase still lands even when no scored
        overlap exists. Each line is printed with its `seen_count` so the
        operator can see how often the precedent has already been reused.

    python -m src.cli kb stats

Knowledge-base CLI surface (add / search / list / prune / export):

    python -m src.cli kb add --intent "..." --tags a,b --body "..."
        Write one knowledge entry. `--intent "..."` is the human-readable
        intent the entry encodes, `--tags a,b` is the comma-separated tag
        list it is filed under, and `--body "..."` is the rule text. The
        entry is appended to `kb/entries/` with status `candidate`, a zero
        hit count, and a freshly minted id.

    python -m src.cli kb search "<query>" --top-k 5 --min-score 0.7
        Retrieve the most relevant entries for `<query>`. `--top-k 5`
        caps the result set at five hits and `--min-score 0.7` drops any
        hit whose similarity falls below the threshold, so a weak match
        never reaches the prompt. Scoring uses embedding cosine similarity
        over `kb/base.jsonl`; when the embedding index

Recurring-pattern distillation and the matching coverage census:

    python -m src.cli kb distill [--days N] [--min-count 3]
        Read the raw task logs for the trailing `--days N` window
        (default 30), group the runs by task signature, and promote every
        signature seen at