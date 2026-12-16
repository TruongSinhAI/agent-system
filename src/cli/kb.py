#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

New top-level command group `kb`, registered on the root parser in
`src/cli/__main__.py` so it appears in `--help` alongside the other
top-level commands. It owns the entry tree in `kb/entries/` (one JSON file
per entry) and the compact retrieval index in `kb/base.jsonl`, and it
exposes exactly four subcommands:

    python -m src.cli kb add <text> [--tags a,b] [--source path]
        Append one entry to the store. `<text>` is the rule body,
        `--tags a,b` takes the comma-separated tags to file it under, and
        `--source path` records where the entry came from so provenance
        survives promotion. The entry lands under `kb/entries/` with status
        `candidate`, hit count zero, and a freshly minted id.

    python -m src.cli kb search <query> [--limit N]
        Rank the store against `<query>` and print the hits highest score
        first. Each line carries its rank, its blended score, and the full
        `action_sequence` of the entry, so the operator can inspect exactly
        what the system would have recalled for this query. `--limit N`
        caps the result set and defaults to `TOP_K_DEFAULT`.

    python -m src.cli kb stats
        Print the store census: entry count, tag distribution, the top 10
        entries by hit_count, and the oldest untouched entry (the oldest
        one still at hit count zero).

    python -m src.cli kb prune --unused-days 90 --dry-run
        Drop entries that no longer earn their place. `--unused-days 90` is
        the age threshold for entries that have never been hit, and
        `--dry-run` prints the entries that would be removed and writes
        nothing; without it the removal is applied.

`kb stats` is also called from the daily summary, so KB growth is reported
alongside the task counts rather than only on demand.
"""