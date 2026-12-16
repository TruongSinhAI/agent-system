#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

New top-level command group `kb`, registered on the root parser in
`src/cli/main.py` alongside the existing top-level commands so it
appears in `--help`. It owns the task-record corpus in
`knowledge/base.jsonl` (one JSON object per line, each carrying `id`,
`signature`, `category`, `steps`, `note`, `tags`, `hit_count`,
`confidence`, `domain`, `last_hit`, `status`, and `created_at`) and
exposes the four verbs below.

    python -m src.cli kb search <query>
        Scores every entry with a BM25 pass over `signature`,
        `category`, and `note`, optionally blended with an embedding
        similarity term when an embedder is configured, and prints the
        top 5 hits with their score and id.

    python -m src.cli kb add --signature --category --steps --confidence
        Appends a new record built from `--signature`, `--category`,
        and the `--steps` payload to the corpus, stamped with the
        supplied `--confidence`.

    python -m src.cli kb promote --id <id> --to rules/
        Writes a matching rule file into `--to rules/` from the
        high-hit entry `<id>`, so the entry is loaded verbatim on every
        run.

    python -m src.cli kb stats
        Prints the entry count, the top-10 entries by `hit_count`, the
        stale entries (hit_count=0 for 30 days), and the coverage % of
        the last 7 days' task signatures.

The `kb` group is registered in the main argparse/click entrypoint next
to the existing commands, and every verb accepts `--json` so its output
can be consumed by scripting.
"""