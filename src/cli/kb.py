#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

New top-level command group `kb`, registered on the root parser in
`src/cli/__main__.py` so it appears in `--help` alongside the other
top-level commands. It owns the knowledge store in `knowledge/base.jsonl`
(one JSON object per line, each carrying `id`, `intent`, `body`, `tags`,
and `ingested_at`) and exposes exactly four subcommands:

    python -m src.cli kb add --intent TEXT --body TEXT --tags a,b
        Ingest one entry. `--intent TEXT` is the short statement of what
        the entry is for, `--body TEXT` is the rule body that gets injected
        into prompts, and `--tags a,b` takes the comma-separated tags to
        file it under. The entry is appended to `knowledge/base.jsonl`
        with a freshly minted id and `ingested_at` stamped to now.

    python -m src.cli kb search <query> --top-k 5
        Retrieve against `<query>` using BM25 over the store, falling back
        to embedding cosine when an embedding is available for the corpus.
        Each hit is printed as its score followed by its entry id,
        highest score first; `--top-k 5` caps the result set.

    python -m src.cli kb stats
        Print the store census: entry count, tag histogram, last-ingest
        date, and average body length.

    python -m src.cli kb prune --older-than 90d --dry-run
        Drop entries that have gone stale. `--older-than 90d` is the age
        threshold measured from `ingested_at`, and `--dry-run` prints the
        entries that would be removed and writes nothing; without it the
        removal is applied.

`kb search` is also wired into the task executor: before planning, the
top-3 matching entries for the task description are injected into the
system prompt, and the entry ids that were injected are logged as
`retrieved_kb_ids` on the task record so retrieval is auditable after the
fact.
"""