#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

New top-level command group `kb`, registered on the root parser in
`src/cli/main.py` alongside the existing top-level commands so it
appears in `--help`. It owns the task-record corpus in
`knowledge/base.jsonl` (one JSON object per line, each carrying `id`,
`signature`, `note`, `tags`, `hit_count`, `confidence`, `domain`,
`last_hit`, `status`, and `created_at`) and exposes the subcommands
below. The `kb search` subcommand is additionally called by the task
dispatcher, and `kb stats` is invoked by the daily summary job so the
corpus's hit rate lands in the morning digest.

    python -m src.cli kb add <text> [--tags a,b]
        Appends a new record built from `<text>` to the corpus,
        tagged with the comma-separated `--tags` list.

    python -m src.cli kb search <query> [--top-k N] [--min-score F]
        Ranks entries with BM25 over `signature` and `note`, optionally
        blended with an embedding cosine term, drops anything scoring
        below `--min-score F`, and prints the best `--top-k N` hits.

    python -m src.cli kb stats
        Prints the entry count, the tag histogram, and staleness
        bucketed by `last_hit`.

    python -m src.cli kb prune --older-than 90d --unused
        Evicts records older than the `--older-than 90d` window and,
        with `--unused`, those never retrieved.

    python -m src.cli kb export --format jsonl|md
        Dumps the whole corpus as JSON Lines or as Markdown for backup
        or review.

`kb search` is wired into the task dispatcher: the top-3 matching
entries are injected into the prompt as a `## Relevant prior
knowledge` block, and each retrieved entry has its `hit_count`
incremented and `last_hit` stamped. `kb stats` is wired into the
existing daily job, which appends its output to `logs/daily_digest.md`
so the hit rate is visible every morning.
"""